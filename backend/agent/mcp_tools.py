"""MCP (Model Context Protocol) servers as Native agent tools.

Each configured server is started once per process (a stdio program such as
``npx -y @drawio/mcp``, or a Streamable HTTP ``url``) and kept connected on a
private asyncio loop thread. Its tools are offered to the Native model as
``mcp__<server>__<tool>`` with the server's own JSON schema, and calls are
routed back to the server.

This is the MCP *client* of the Native provider only. The MCP servers that
MyHarness itself provides to other providers (``acp_ask_mcp.py`` for ACP
agents, the in-process ask server in ``claude_agent_provider.py``) are
unrelated; Codex and Claude sessions use their own MCP configuration.

Server spec (agent_config.yaml ``mcp.servers``, or Settings > MCP, which
replaces that list on this machine; see backend/mcp_settings.py)::

    name: drawio                 # [A-Za-z0-9_-], used in the tool names
    enabled: true
    command: npx                 # stdio server ...
    args: ["-y", "@drawio/mcp"]
    env: {DRAWIO_BROWSER: "off"}
    cwd: ""
    url: ""                      # ... or a Streamable HTTP endpoint
    headers: {}
    approval: ask                # ask | never  (auto_approve mode never asks)
    tools: []                    # allowlist of tool names; empty = all
    timeout: 120                 # seconds per tool call

Starting is non-blocking: tools appear once the server has answered
``initialize`` and ``tools/list``. A server that fails shows its error in
Settings > MCP and offers no tools.
"""
from __future__ import annotations

import asyncio
import atexit
import builtins
import contextlib
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path

TOOL_PREFIX = "mcp__"
SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
APPROVAL_CHOICES = ("ask", "never")
DEFAULT_TIMEOUT = 120
START_TIMEOUT = 180  # the first `npx` run downloads the package
MAX_DESCRIPTION = 1500
_LOG_TAIL_BYTES = 4000
# Passed through to stdio servers on top of the MCP SDK's safe default set, so
# npx/pip behind a company proxy keep working.
_PASS_ENV = (
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_OPTIONS",
    "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMDATA", "SYSTEMDRIVE", "TMP", "TEMP",
)
# The MCP SDK raises anyio exception groups; BaseExceptionGroup is 3.11+.
_EXCEPTION_GROUP = getattr(builtins, "BaseExceptionGroup", None)


class ConfigError(ValueError):
    pass


def available() -> tuple[bool, str]:
    """Whether the `mcp` Python package is installed."""
    try:
        import mcp  # noqa: F401
    except ImportError:
        return False, "The Python package 'mcp' is not installed (pip install -r requirements.txt)."
    return True, ""


# ── config ───────────────────────────────────────────────────────────────────

def _truthy(value) -> bool:
    return value if isinstance(value, bool) else str(value).strip().lower() in ("true", "1", "yes", "on")


def _str_map(value, what: str) -> dict:
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{what} must be a mapping of names to values.")
    return {str(k): "" if v is None else str(v) for k, v in value.items() if str(k).strip()}


def normalize_server(raw, name: str | None = None) -> dict:
    """A validated server spec with every field present. Raises ConfigError."""
    if not isinstance(raw, dict):
        raise ConfigError("Each MCP server must be a mapping.")
    name = str(raw.get("name") or name or "").strip()
    if not SERVER_NAME_RE.match(name):
        raise ConfigError(f"MCP server name {name!r}: use 1-32 letters, digits, '-' or '_'.")
    command = str(raw.get("command") or "").strip()
    url = str(raw.get("url") or "").strip()
    if bool(command) == bool(url):
        raise ConfigError(f"MCP server {name}: set either a command or a url.")
    if url and not re.match(r"^https?://", url):
        raise ConfigError(f"MCP server {name}: the url must start with http:// or https://.")
    args = raw.get("args") or []
    if isinstance(args, str):
        args = args.split()
    if not isinstance(args, list):
        raise ConfigError(f"MCP server {name}: args must be a list.")
    approval = str(raw.get("approval") or "ask").strip().lower()
    if approval not in APPROVAL_CHOICES:
        raise ConfigError(f"MCP server {name}: approval must be one of {', '.join(APPROVAL_CHOICES)}.")
    tools = raw.get("tools") or []
    if isinstance(tools, str):
        tools = [t for t in re.split(r"[\s,]+", tools) if t]
    if not isinstance(tools, list):
        raise ConfigError(f"MCP server {name}: tools must be a list of tool names.")
    try:
        timeout = int(raw.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        raise ConfigError(f"MCP server {name}: timeout must be a number of seconds.") from None
    return {
        "name": name,
        "enabled": _truthy(raw.get("enabled", True)),
        "command": command,
        "args": [str(a) for a in args],
        "env": _str_map(raw.get("env"), f"MCP server {name}: env"),
        "cwd": str(raw.get("cwd") or "").strip(),
        "url": url,
        "headers": _str_map(raw.get("headers"), f"MCP server {name}: headers"),
        "approval": approval,
        "tools": [str(t) for t in tools],
        "timeout": max(5, min(timeout, 3600)),
    }


def normalize_servers(raw) -> list[dict]:
    """A list (or a name -> spec mapping, as hand-written YAML may use)."""
    if raw in (None, "", {}):
        return []
    if isinstance(raw, dict):
        items = [normalize_server(spec or {}, name) for name, spec in raw.items()]
    elif isinstance(raw, list):
        items = [normalize_server(spec) for spec in raw]
    else:
        raise ConfigError("mcp.servers must be a list.")
    names = [s["name"] for s in items]
    duplicate = next((n for n in names if names.count(n) > 1), None)
    if duplicate:
        raise ConfigError(f"MCP server name {duplicate!r} is used twice.")
    return items


def config_from_yaml(config: dict) -> tuple[bool, list[dict], str]:
    """(enabled, servers, error) from agent_config.yaml's ``mcp`` section."""
    section = config.get("mcp") if isinstance(config, dict) else None
    if not isinstance(section, dict):
        return False, [], ""
    enabled = _truthy(section.get("enabled", False))
    try:
        return enabled, normalize_servers(section.get("servers")), ""
    except ConfigError as exc:
        return enabled, [], str(exc)


# ── tool names ───────────────────────────────────────────────────────────────

def is_mcp_tool(name: str) -> bool:
    return isinstance(name, str) and name.startswith(TOOL_PREFIX)


def tool_name(server: str, tool: str) -> str:
    """mcp__<server>__<tool>, limited to the characters/length every API accepts."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", tool)
    full = f"{TOOL_PREFIX}{server}__{safe}"
    if len(full) > 64:
        digest = hashlib.sha1(tool.encode("utf-8")).hexdigest()[:8]
        full = full[:55] + "_" + digest
    return full


def split_tool_name(full_name: str) -> tuple[str, str]:
    """(server, tool) of mcp__<server>__<tool>, for display."""
    if not is_mcp_tool(full_name):
        return "", full_name
    server, _sep, tool = full_name[len(TOOL_PREFIX):].partition("__")
    return server, tool


_PATH_KEY = re.compile(r"(path|file|dir|folder)", re.I)
_ABS_PATH = re.compile(r"^(?:/|~[/\\]|[A-Za-z]:[\\/]|\\\\)")


def argument_paths(arguments, key: str = "") -> list[str]:
    """Local file paths named in tool arguments: values of path-like keys, or absolute paths.

    Used to hold MCP calls to the same outside-path and protected-file rules as
    the built-in tools (draw.io's get_page/set_page take a local `path`).
    """
    found: list[str] = []
    if isinstance(arguments, dict):
        for k, v in arguments.items():
            found += argument_paths(v, str(k))
    elif isinstance(arguments, list):
        for v in arguments:
            found += argument_paths(v, key)
    elif isinstance(arguments, str):
        value = arguments.strip()
        single = value and "\n" not in value and len(value) < 1024
        looks_like_path = (single and _PATH_KEY.search(key)
                           and not re.match(r"^[a-z][a-z0-9+.-]*://", value, re.I))
        if looks_like_path or (single and _ABS_PATH.match(value)):
            found.append(os.path.expanduser(value))
    return found


def format_result(result) -> str:
    """A CallToolResult as tool-result text for the model."""
    parts = []
    for item in getattr(result, "content", None) or []:
        kind = getattr(item, "type", "")
        if kind == "text":
            parts.append(item.text)
        elif kind in ("image", "audio"):
            size = len(getattr(item, "data", "") or "") * 3 // 4
            parts.append(f"[{kind} {getattr(item, 'mimeType', '')}, {size} bytes, not shown]")
        elif kind == "resource_link":
            parts.append(f"[resource] {getattr(item, 'name', '')}: {getattr(item, 'uri', '')}")
        elif kind == "resource":
            resource = getattr(item, "resource", None)
            text = getattr(resource, "text", None)
            parts.append(text if text is not None else f"[resource {getattr(resource, 'uri', '')}, binary]")
        else:
            parts.append(str(item))
    structured = getattr(result, "structuredContent", None)
    if not parts and structured is not None:
        parts.append(json.dumps(structured, ensure_ascii=False, indent=2))
    text = "\n".join(p for p in parts if p) or "(no output)"
    return f"ERROR: {text}" if getattr(result, "isError", False) else text


def _error_text(exc: BaseException) -> str:
    """The innermost useful message of an exception (group)."""
    while _EXCEPTION_GROUP is not None and isinstance(exc, _EXCEPTION_GROUP) and exc.exceptions:
        exc = exc.exceptions[0]
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "The server did not answer in time."
    if isinstance(exc, FileNotFoundError):
        return f"Program not found: {exc.filename or exc}. Is it installed and on PATH?"
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


# ── manager ──────────────────────────────────────────────────────────────────

class _Server:
    def __init__(self, spec: dict):
        self.spec = spec
        self.state = "stopped"  # stopped | starting | ready | error
        self.error = ""
        self.tools: list = []  # mcp.types.Tool, after the allowlist
        self.names: dict[str, str] = {}  # full tool name -> server tool name
        self.session = None
        self.stop_event: asyncio.Event | None = None
        self.task = None
        self.started_at = 0.0
        self.server_info = ""
        self.log_path: str = ""


class McpManager:
    def __init__(self):
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._servers: dict[str, _Server] = {}
        self.enabled = False
        self.log_dir: str = ""
        self._disabled: list[dict] = []

    # loop

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None or not self._thread or not self._thread.is_alive():
                loop = asyncio.new_event_loop()
                thread = threading.Thread(target=loop.run_forever, name="mcp-servers", daemon=True)
                thread.start()
                self._loop, self._thread = loop, thread
            return self._loop

    def _submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())

    # lifecycle

    def configure(self, enabled: bool, specs: list[dict], log_dir: str = "") -> None:
        """Start, stop or restart servers so the running set matches `specs` (non-blocking)."""
        with self._lock:
            if log_dir:
                self.log_dir = log_dir
            self.enabled = bool(enabled)
            wanted = {s["name"]: s for s in specs if self.enabled and s.get("enabled", True)}
            for name in list(self._servers):
                if name not in wanted or self._servers[name].spec != wanted[name]:
                    self._stop(self._servers.pop(name))
            for name, spec in wanted.items():
                if name not in self._servers:
                    self._start(spec)
            # Disabled servers are listed (stopped) so Settings can show them.
            self._disabled = [s for s in specs if s["name"] not in wanted]

    def restart(self, name: str) -> bool:
        with self._lock:
            server = self._servers.get(name)
            if server is None:
                return False
            self._stop(server)
            self._start(server.spec)
            return True

    def shutdown(self) -> None:
        with self._lock:
            servers = list(self._servers.values())
            for server in servers:
                self._stop(server)
            self._servers.clear()
        # Give stdio children a moment to be terminated by the SDK.
        for _ in range(30):
            if not any(s.task is not None and not s.task.done() for s in servers):
                break
            time.sleep(0.1)

    def _start(self, spec: dict) -> None:
        ok, error = available()
        server = _Server(spec)
        self._servers[spec["name"]] = server
        if not ok:
            server.state, server.error = "error", error
            return
        server.state = "starting"
        server.started_at = time.time()
        if spec["command"]:
            server.log_path = self._log_path(spec["name"])
        server.task = self._submit(self._run(server))

    def _stop(self, server: _Server) -> None:
        loop = self._loop
        if loop is not None and server.stop_event is not None:
            loop.call_soon_threadsafe(server.stop_event.set)
        elif server.task is not None:
            server.task.cancel()
        server.state = "stopped"

    def _log_path(self, name: str) -> str:
        folder = Path(self.log_dir or os.path.join(tempfile.gettempdir(), "myharness-mcp"))
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            folder = Path(tempfile.gettempdir())
        return str(folder / f"{name}.log")

    async def _run(self, server: _Server) -> None:
        from mcp import ClientSession, StdioServerParameters

        spec = server.spec
        server.stop_event = asyncio.Event()
        try:
            async with contextlib.AsyncExitStack() as stack:
                if spec["url"]:
                    from mcp.client.streamable_http import streamablehttp_client
                    read, write, _session_id = await stack.enter_async_context(
                        streamablehttp_client(spec["url"], headers=spec["headers"] or None))
                else:
                    from mcp.client.stdio import get_default_environment, stdio_client
                    env = get_default_environment()
                    env.update({k: os.environ[k] for k in _PASS_ENV if k in os.environ})
                    env.update(spec["env"])
                    params = StdioServerParameters(
                        command=spec["command"], args=spec["args"], env=env,
                        cwd=spec["cwd"] or None, encoding_error_handler="replace")
                    errlog = stack.enter_context(open(server.log_path, "a", encoding="utf-8", errors="replace"))
                    errlog.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} start: "
                                 f"{spec['command']} {' '.join(spec['args'])}\n")
                    errlog.flush()
                    read, write = await stack.enter_async_context(stdio_client(params, errlog=errlog))
                session = await stack.enter_async_context(ClientSession(read, write))
                init = await asyncio.wait_for(session.initialize(), START_TIMEOUT)
                info = getattr(init, "serverInfo", None)
                server.server_info = f"{getattr(info, 'name', '')} {getattr(info, 'version', '')}".strip()
                tools, cursor = [], None
                while True:
                    page = await asyncio.wait_for(session.list_tools(cursor), 60)
                    tools.extend(page.tools)
                    cursor = getattr(page, "nextCursor", None)
                    if not cursor:
                        break
                allow = set(spec["tools"])
                server.tools = [t for t in tools if not allow or t.name in allow]
                server.names = {tool_name(spec["name"], t.name): t.name for t in server.tools}
                server.session = session
                server.state, server.error = "ready", ""
                await server.stop_event.wait()
        except asyncio.CancelledError:
            pass
        except BaseException as exc:  # noqa: BLE001 - reported in Settings, never raised
            server.state, server.error = "error", _error_text(exc)
        finally:
            server.session = None
            if server.state != "error":
                server.state = "stopped"

    # agent side

    def _ready_servers(self) -> list[_Server]:
        with self._lock:
            return [s for s in self._servers.values() if s.state == "ready" and s.session is not None]

    def tool_schemas(self, read_only: bool = False) -> list[dict]:
        """OpenAI-style function schemas of every ready server's tools."""
        if not self.enabled:
            return []
        schemas = []
        for server in self._ready_servers():
            for full, tool in zip(server.names, server.tools):
                annotations = getattr(tool, "annotations", None)
                if read_only and not getattr(annotations, "readOnlyHint", False):
                    continue
                params = tool.inputSchema if isinstance(tool.inputSchema, dict) else {}
                params = {"type": "object", "properties": {}, **params}
                description = (tool.description or getattr(tool, "title", None) or tool.name).strip()
                if len(description) > MAX_DESCRIPTION:
                    description = description[:MAX_DESCRIPTION].rstrip() + "…"
                schemas.append({"type": "function", "function": {
                    "name": full,
                    "description": f"[MCP server '{server.spec['name']}'] {description}",
                    "parameters": params,
                }})
        return schemas

    def _find(self, full_name: str):
        for server in self._ready_servers():
            if full_name in server.names:
                return server, server.names[full_name]
        return None, None

    def approval(self, full_name: str) -> str:
        """The server's approval setting for this tool ('ask' when unknown)."""
        server_name, _tool = split_tool_name(full_name)
        with self._lock:
            server = self._servers.get(server_name)
            return server.spec["approval"] if server else "ask"

    def is_read_only(self, full_name: str) -> bool:
        server, tool = self._find(full_name)
        if server is None:
            return False
        match = next((t for t in server.tools if t.name == tool), None)
        return bool(getattr(getattr(match, "annotations", None), "readOnlyHint", False))

    def call(self, full_name: str, arguments: dict) -> str:
        server, tool = self._find(full_name)
        if server is None:
            return (f"ERROR: {full_name} is not available: its MCP server is not connected. "
                    "Do not retry; tell the user to check Settings > MCP.")
        timeout = server.spec["timeout"]
        session = server.session
        future = self._submit(session.call_tool(
            tool, arguments or {}, read_timeout_seconds=timedelta(seconds=timeout)))
        try:
            return format_result(future.result(timeout + 10))
        except Exception as exc:  # noqa: BLE001
            future.cancel()
            message = _error_text(exc)
            if type(exc).__name__ in ("ClosedResourceError", "BrokenResourceError", "EndOfStream"):
                server.state, server.error = "error", "The server process ended. Restart it in Settings > MCP."
                message = server.error
            return f"ERROR: MCP tool {tool} on {server.spec['name']} failed: {message}"

    # settings side

    def status(self) -> list[dict]:
        with self._lock:
            rows = []
            for server in self._servers.values():
                rows.append({
                    "name": server.spec["name"],
                    "state": server.state,
                    "error": server.error,
                    "server_info": server.server_info,
                    "tools": [{"name": t.name, "full_name": full,
                               "description": (t.description or "").strip().split("\n", 1)[0][:200],
                               "read_only": bool(getattr(getattr(t, "annotations", None), "readOnlyHint", False))}
                              for full, t in zip(server.names, server.tools)],
                    "log": server.log_path,
                    "log_tail": _tail(server.log_path),
                })
            for spec in self._disabled:
                rows.append({"name": spec["name"], "state": "off", "error": "", "server_info": "",
                             "tools": [], "log": "", "log_tail": ""})
            return rows


def _tail(path: str) -> str:
    if not path:
        return ""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _LOG_TAIL_BYTES))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


manager = McpManager()
atexit.register(manager.shutdown)


def start_from_config(config: dict, log_dir: str = "") -> str:
    """Configure the manager from agent_config.yaml (plain CLI/TUI); returns a config error, if any."""
    enabled, servers, error = config_from_yaml(config)
    manager.configure(enabled, servers, log_dir)
    return error
