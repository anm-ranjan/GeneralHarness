from __future__ import annotations

import time
_IMPORT_STARTED = time.perf_counter()

import asyncio
import mimetypes
import os
import sys
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path

# Add the backend directory and the bundled agent source to the Python path
_BACKEND_DIR = str(Path(__file__).resolve().parent)
_AGENT_DIR = str(Path(__file__).resolve().parent / "agent")
for _dir in (_BACKEND_DIR, _AGENT_DIR):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

# This module is imported as "backend.web_app" (tests), "web_app" (flat), or
# run as a script ("__main__"). Helper and route modules access mutable server
# state through "import web_app", so alias this module object under that name
# to guarantee a single shared instance regardless of how it was first loaded.
sys.modules.setdefault("web_app", sys.modules[__name__])

import threading

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

import shutil

import fleet_bridge
import performance_log
from session_store import SessionStore
from web_session import SessionManager

import utils
import mcp_settings
import mcp_tools
import native_settings
import audio_transcription
from web_desktop import (
    DesktopAwareStaticFiles,
    _desktop_backend_host,
    _forced_content_type,
    _is_desktop_request,
    _reject_browser_ui_if_electron_only,
)


def _resolve_path(p: str) -> str:
    """Resolve a path to an absolute canonical form.

    Uses abspath only — realpath mangles UNC paths on Windows by resolving
    mapped drives or changing prefix forms, causing path comparisons to fail.
    """
    return os.path.normpath(os.path.abspath(p))


# ── globals ────────────────────────────────────────────────────────

_DATA_DIR = os.environ.get(
    "MYHARNESS_WEB_DATA_DIR",
    utils.DATA_DIR,
)

_STATIC_DIR = os.environ.get(
    "MYHARNESS_WEB_STATIC_DIR",
    str(Path(__file__).resolve().parent.parent / "frontend" / "dist"),
)

_WORKSPACES_DIR = Path(_DATA_DIR) / "workspaces"
_CHATS_DIR = _WORKSPACES_DIR
_MATERIALIZATIONS_DIR = Path(_DATA_DIR) / "temporary-materializations"
# Routine-agent run sandboxes; the parent is registered once as an allowed path
# (_agent_workspace_dir reads _DATA_DIR at call time, like the store does).
_AGENT_RUNS_DIR = Path(_DATA_DIR) / "agent_runs"

_store: SessionStore | None = None
_manager = SessionManager()


class _SessionMessageCache(OrderedDict):
    """LRU cache of in-memory agent history, keyed by session.

    Entries are rebuildable from the persisted event log via
    ``_restore_session_messages``, so evicting a cold session costs one replay
    on next use rather than losing anything. Sessions with an active run are
    never evicted.
    """

    max_entries = 24

    def __getitem__(self, key):
        value = super().__getitem__(key)
        self.move_to_end(key)
        return value

    def get(self, key, default=None):
        return self[key] if key in self else default

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.move_to_end(key)
        self._evict()

    def _evict(self) -> None:
        if len(self) <= self.max_entries:
            return
        newest = next(reversed(self))
        for session_id in list(self):
            if len(self) <= self.max_entries:
                break
            if session_id == newest:
                continue
            if _manager.get_active_run(session_id) is not None:
                continue
            del self[session_id]


_session_messages: _SessionMessageCache = _SessionMessageCache()
_uvicorn_server: "uvicorn.Server | None" = None

# Per-session run locks: enqueue/dequeue/start/finish races are session-scoped,
# so sessions no longer serialize against each other on a single global lock.
_run_locks: dict[str, threading.RLock] = {}
_run_locks_guard = threading.Lock()


def _run_lock_for(session_id: str) -> threading.RLock:
    with _run_locks_guard:
        lock = _run_locks.get(session_id)
        if lock is None:
            lock = threading.RLock()
            _run_locks[session_id] = lock
        return lock


def _discard_run_lock(session_id: str) -> None:
    """Drop a deleted session's lock and stop any background shell jobs
    (shell_run(background=true)) it left running - there is no route back to
    shell_check/shell_kill for them once the session is gone. Callers ensure
    no run is active."""
    with _run_locks_guard:
        _run_locks.pop(session_id, None)
    utils.kill_all_background_jobs(session_id)


def _agent_workspace_dir(session_id: str) -> str:
    """Private working folder of one routine-agent run (deleted with the run)."""
    path = Path(_DATA_DIR) / "agent_runs" / session_id
    path.mkdir(parents=True, exist_ok=True)
    return str(path.resolve())


def _chat_workspace_dir(chat_id: str) -> str:
    """Per-chat sandboxed workspace for the general-purpose agent.

    Lives under the web data dir (outside any user path) and is registered as an
    allowed path so the agent may read/write/run inside it. Cleaned up with the chat.
    """
    path = _CHATS_DIR / chat_id
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


# Windows can inherit a registry MIME mapping that reports built Vite bundles
# as text/plain. Chromium refuses to execute module scripts with that MIME.
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")


def _codex_app_server_available() -> bool:
    return utils.CODEX_APP_SERVER_ENABLED and shutil.which(utils.CODEX_APP_SERVER_BINARY) is not None


def _claude_agent_available() -> bool:
    return utils.CLAUDE_AGENT_ENABLED and shutil.which(utils.CLAUDE_AGENT_BINARY) is not None


def _native_available() -> bool:
    return utils.native_enabled()


def _acp_available(provider: str) -> bool:
    import acp_provider

    return acp_provider.agent_available(acp_provider.agent_for(provider))


def _provider_available(provider: str) -> bool:
    import acp_provider

    if provider == "native":
        return _native_available()
    if provider == "codex-app-server":
        return _codex_app_server_available()
    if provider == "claude-agent":
        return _claude_agent_available()
    if acp_provider.is_acp(provider):
        return _acp_available(provider)
    return False


# ── app ────────────────────────────────────────────────────────────

@asynccontextmanager
async def _lifespan(app: FastAPI):
    global _store
    performance_log.configure(utils.LOG_DIR)
    performance_log.record("backend_imports", _IMPORT_STARTED)
    started = time.perf_counter()
    _store = SessionStore(_DATA_DIR, database_filename=utils.DATABASE_FILENAME)
    utils.prune_old_logs()
    reset_count = _store.reset_running_sessions()
    performance_log.record("startup_session_recovery", started, reset=reset_count)
    _CHATS_DIR.mkdir(parents=True, exist_ok=True)
    utils.register_allowed_path(str(_CHATS_DIR))
    import acp_provider

    # The ACP agents' last reported model lists survive restarts here.
    acp_provider.CATALOG_FILE = os.path.join(_DATA_DIR, "acp_models.json")
    # Port and token of the socket behind ACP agents' ask_user tool (mode 600).
    acp_provider.ASK_FILE = os.path.join(_DATA_DIR, "acp_ask.json")
    _MATERIALIZATIONS_DIR.mkdir(parents=True, exist_ok=True)
    utils.register_allowed_path(str(_MATERIALIZATIONS_DIR))
    _AGENT_RUNS_DIR.mkdir(parents=True, exist_ok=True)
    utils.register_allowed_path(str(_AGENT_RUNS_DIR))
    _manager.set_event_loop(asyncio.get_event_loop())
    performance_log.record("backend_ready", _IMPORT_STARTED)
    fleet_bridge.tunnels.start()
    # The native context window comes from OpenRouter when it can; the lookup
    # may need the network, so it runs beside startup rather than in it.
    native_settings.resolve_context_window_in_background()
    # MCP servers for Native tools start in the background (Settings > MCP).
    mcp_settings.apply_saved()
    yield
    mcp_tools.manager.shutdown()
    fleet_bridge.tunnels.stop()
    shutdown_codex_runtime()
    shutdown_acp_runtime()
    utils.kill_all_background_jobs()
    if _store is not None:
        _store.close()


app = FastAPI(title=utils.APP_NAME, version="0.1.0", lifespan=_lifespan)


@app.middleware("http")
async def measure_session_requests(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    route = request.scope.get("route")
    template = getattr(route, "path", "")
    if request.method == "GET" and template in {"/api/sessions", "/api/sessions/{session_id}", "/api/sessions/{session_id}/events", "/api/sessions/{session_id}/metrics"}:
        performance_log.record("session_http", started, route=template, status=response.status_code,
                               response_bytes=int(response.headers.get("content-length", 0)))
    return response

def _session_provider(session_id: str) -> str | None:
    meta = _store.load_session(session_id) if _store is not None else None
    return getattr(meta, "provider", None)


import thread_guard  # noqa: E402

app.middleware("http")(thread_guard.make_middleware(_session_provider))

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── routers ────────────────────────────────────────────────────────

import web_routes.system
import web_routes.sessions
import web_routes.runs
import web_routes.workspace
import web_routes.usage
import web_routes.project_knowledge
import web_routes.agents

# Settings saved from the Native Settings tab override agent_config.yaml.
native_settings.apply_saved()

app.include_router(web_routes.system.router)
app.include_router(web_routes.sessions.router)
app.include_router(web_routes.runs.router)
app.include_router(web_routes.workspace.router)
app.include_router(web_routes.usage.router)
app.include_router(web_routes.project_knowledge.router)
app.include_router(web_routes.agents.router)


# ── static frontend ───────────────────────────────────────────────

if os.path.isdir(_STATIC_DIR):
    @app.get("/")
    def index(request: Request):
        _reject_browser_ui_if_electron_only(request)
        for name in ("index.html", "prototype.html"):
            path = os.path.join(_STATIC_DIR, name)
            if os.path.isfile(path):
                # This entry point selects the current hashed JS/CSS bundles.
                # Never reuse an older HTML document after rebuilding the app.
                return FileResponse(path, headers={"Cache-Control": "no-store"})
        raise HTTPException(status_code=404, detail="No frontend found")

    _assets_dir = os.path.join(_STATIC_DIR, "assets")
    if os.path.isdir(_assets_dir):
        app.mount("/assets", DesktopAwareStaticFiles(directory=_assets_dir), name="assets")
    _vendor_dir = os.path.join(_STATIC_DIR, "vendor")
    if os.path.isdir(_vendor_dir):
        # Bundled third-party scripts (Chart.js) for sandboxed html previews.
        app.mount("/vendor", DesktopAwareStaticFiles(directory=_vendor_dir), name="vendor")
    app.mount("/static", DesktopAwareStaticFiles(directory=_STATIC_DIR), name="static")


# ── compatibility re-exports ──────────────────────────────────────
# Helper and route callables kept addressable as web_app.<name> for tests
# and any external callers that predate the router split.

from web_models import (  # noqa: F401
    AudioTranscriptionRequest,
    ApprovalResponse,
    BrowseDirectoryRequest,
    CredentialUpdateRequest,
    CreateChatRequest,
    CreateProjectRequest,
    CreateSessionRequest,
    CreateTaskRequest,
    EventEnvelope,
    EventType,
    MoveSessionRequest,
    QueuedMessage,
    RenameProjectRequest,
    RenameSessionRequest,
    RenameTaskRequest,
    SendMessageRequest,
    UpdateRunSettingsRequest,
)
from web_helpers import (  # noqa: F401
    _codex_external_path_refs,
    _codex_prompt_with_attachments,
    _copy_attachments_to_codex_workspace,
    _copy_images_to_codex_workspace,
    _decode_image_payload,
    _emit_queue_updated,
    _emit_session_event,
    _enqueue_message_locked,
    _native_user_content,
    _path_is_inside,
    _project_root_for_session,
    _queue_payload,
    _restore_session_messages,
    _resolve_chdir_target,
    _save_message_attachments,
    _save_message_images,
    _task_name_for_session,
    _workspace_root_for_session,
)
from web_runs import (  # noqa: F401
    _emit_run_metrics,
    _finish_run_and_start_next,
    _handle_chdir_command,
    _handle_slash_command,
    _message_block_detail,
    _start_agent_run_locked,
    shutdown_acp_runtime,
    shutdown_codex_runtime,
)
from web_routes.system import (  # noqa: F401
    browse_directory,
    codex_status,
    fleet,
    fleet_status,
    get_credentials,
    get_local_image,
    get_project,
    health,
    shutdown_server,
    transcribe_audio,
    update_credentials,
)
from web_routes.sessions import (  # noqa: F401
    _ImportSessionRequest,
    backup_session,
    create_chat,
    import_session,
    create_project,
    create_session,
    create_task,
    delete_last_prompt,
    delete_project,
    delete_session,
    delete_task,
    export_session,
    get_session,
    get_session_attachment,
    get_session_events,
    get_session_acp_status,
    get_session_model_options,
    get_session_metrics,
    list_sessions,
    move_session,
    rename_project,
    rename_session,
    rename_task,
    search_sessions,
    update_session_run_settings,
)
from web_routes.runs import (  # noqa: F401
    _QueueReorderRequest,
    cancel_run,
    interrupt_agent,
    list_agents,
    remove_queued_message,
    reorder_queued_messages,
    resolve_approval,
    send_message,
    session_events,
)
from web_routes.workspace import (  # noqa: F401
    _DiffRequest,
    _GitCommitRequest,
    _GitStageRequest,
    _RevertFileRequest,
    _RevertRunRequest,
    _WorkspaceRenameRequest,
    _WorkspaceSaveRequest,
    workspace_diff,
    workspace_file,
    workspace_git_commit,
    workspace_git_diff,
    workspace_git_stage,
    workspace_git_status,
    workspace_rename_entry,
    workspace_revert_file,
    workspace_revert_run,
    workspace_save_file,
    workspace_tree,
)


# ── entry point ───────────────────────────────────────────────────

def resolve_bind_address(env: dict[str, str] | None = None) -> tuple[str, int]:
    """Resolve the uvicorn bind address.

    Precedence: environment variable > server.* in agent_config.yaml > the
    loopback default. A blank or unparseable value at any level falls through
    to the next one, so a stray empty env var can never bind the process to
    something unintended.
    """
    env = os.environ if env is None else env
    host = (env.get("MYHARNESS_WEB_HOST") or "").strip() or utils.SERVER_HOST or "127.0.0.1"
    raw_port = (env.get("MYHARNESS_WEB_PORT") or "").strip()
    for candidate in (raw_port, utils.SERVER_PORT, 8420):
        try:
            port = int(candidate)
        except (TypeError, ValueError):
            continue
        if 1 <= port <= 65535:
            break
    else:
        port = 8420
    return host, port


def main():
    global _uvicorn_server
    host, port = resolve_bind_address()
    print(f"Starting {utils.APP_NAME} on http://{host}:{port}")
    utils.print_startup_warnings(host, port)
    print(f"Agent source: {_AGENT_DIR}")
    print(f"Data dir: {_DATA_DIR}")
    print(f"Static dir: {_STATIC_DIR}")
    log_level = utils.LOG_LEVEL if utils.LOG_LEVEL in {"critical", "error", "warning", "info", "debug", "trace"} else "info"
    config = uvicorn.Config(app, host=host, port=port, log_level=log_level)
    _uvicorn_server = uvicorn.Server(config)
    _uvicorn_server.run()


if __name__ == "__main__":
    main()
