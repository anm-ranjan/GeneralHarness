"""Claude provider built on the Claude Agent SDK (Claude Code as a library).

Runs the Claude Code harness in-process via ``claude_agent_sdk``, which drives
the locally installed ``claude`` CLI. Authentication reuses the user's Claude
Code login (subscription) or ANTHROPIC_API_KEY — no key is stored here.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import utils
import skill_registry


CLAUDE_PROVIDER_ID = "claude-agent"


class ClaudeAgentRunError(RuntimeError):
    pass


class IdleClock:
    """Inactivity limit for a run, on top of an ``asyncio.timeout`` context.

    Every message from Claude restarts the countdown, and it is suspended
    while the user is answering a question or an approval, so a long
    interview never times out but a stalled run still does.
    """

    def __init__(self, seconds: float):
        self.seconds = seconds
        self._timeout: asyncio.Timeout | None = None
        self._waiting = 0

    def bind(self, timeout: asyncio.Timeout) -> None:
        self._timeout = timeout
        self.touch()

    def _reschedule(self, when: float | None) -> None:
        if self._timeout is None:
            return
        try:
            self._timeout.reschedule(when)
        except RuntimeError:
            # The run's timeout context has already finished.
            self._timeout = None

    def touch(self) -> None:
        if not self._waiting:
            self._reschedule(asyncio.get_running_loop().time() + self.seconds)

    @contextlib.contextmanager
    def waiting_for_user(self):
        self._waiting += 1
        self._reschedule(None)
        try:
            yield
        finally:
            self._waiting -= 1
            self.touch()


# Account, login source and latest rate-limit state, as the SDK last reported
# them. Only SDK-exposed data: get_server_info(), the init message's
# apiKeySource, and RateLimitEvent messages.
_account_lock = threading.Lock()
_account_state: dict[str, Any] = {}


def account_snapshot() -> dict[str, Any]:
    with _account_lock:
        state = dict(_account_state)
        state["rate_limits"] = dict(_account_state.get("rate_limits") or {})
        return state


def _remember_account(**changes: Any) -> None:
    with _account_lock:
        _account_state.update({key: value for key, value in changes.items() if value is not None})
        _account_state["updated_at"] = time.time()


def _remember_rate_limit(message: Any) -> None:
    info = _field(message, "rate_limit_info", None)
    raw = _field(info, "raw", None) if info is not None else None
    if not isinstance(raw, dict) or not raw:
        return
    window = str(raw.get("rateLimitType") or "unknown")
    with _account_lock:
        limits = dict(_account_state.get("rate_limits") or {})
        limits[window] = {**raw, "observed_at": time.time()}
        _account_state["rate_limits"] = limits
        _account_state["updated_at"] = time.time()


def _public_account(info: Any) -> dict[str, Any] | None:
    """Plan and provider from get_server_info(); identity fields are dropped."""
    account = info.get("account") if isinstance(info, dict) else None
    if not isinstance(account, dict):
        return None
    keep = ("subscriptionType", "apiProvider", "tokenSource", "apiKeySource")
    return {key: account[key] for key in keep if account.get(key) is not None}


def probe_account(cli_path: str | None = None, timeout: float = 45.0) -> dict[str, Any]:
    """Read plan and provider without sending a prompt.

    Connects an SDK client (which initialises the CLI but makes no model
    call), reads get_server_info(), and disconnects. Updates the shared
    snapshot and returns it.
    """
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

    async def read() -> Any:
        options = ClaudeAgentOptions(
            cwd=str(Path.home()),
            cli_path=cli_path or None,
            setting_sources=[],
            allowed_tools=[],
            max_turns=1,
            max_buffer_size=_MAX_BUFFER_SIZE,
        )
        async with ClaudeSDKClient(options=options) as client:
            return await client.get_server_info()

    info = asyncio.run(asyncio.wait_for(read(), timeout))
    account = _public_account(info)
    if account:
        _remember_account(account=account)
    return account_snapshot()


def claude_usage_metrics(result_msg: Any) -> list[dict[str, Any]]:
    """One record per model from ResultMessage.model_usage, else the run total."""
    records: list[dict[str, Any]] = []
    model_usage = _field(result_msg, "model_usage", None)
    if isinstance(model_usage, Mapping):
        for model, entry in model_usage.items():
            if not isinstance(entry, Mapping):
                continue

            def count(key: str) -> int:
                value = entry.get(key)
                return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

            read = count("cacheReadInputTokens")
            write = count("cacheCreationInputTokens")
            record = {
                "provider": CLAUDE_PROVIDER_ID,
                "model": str(model),
                # Anthropic counts cache reads/writes outside input_tokens.
                "input_tokens": count("inputTokens") + read + write,
                "cache_read_tokens": read,
                "cache_write_tokens": write,
                "output_tokens": count("outputTokens"),
            }
            cost = entry.get("costUSD")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
                record["cost_usd"] = float(cost)
            records.append(record)
    if records:
        return records
    usage = _field(result_msg, "usage", None)
    if not isinstance(usage, Mapping):
        return []
    record = {"provider": CLAUDE_PROVIDER_ID, "model": "", "usage": dict(usage)}
    cost = _field(result_msg, "total_cost_usd", None)
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
        record["cost_usd"] = float(cost)
    return [record]


def _canonical_allowed_roots(allowed_roots: list[str]) -> list[str]:
    roots: list[str] = []
    for root in allowed_roots:
        try:
            path = Path(root).expanduser().resolve()
        except OSError:
            continue
        if path.is_dir():
            roots.append(str(path))
    return list(dict.fromkeys(roots))


def _path_is_within(path: Path, roots: list[str]) -> bool:
    for root in roots:
        try:
            path.relative_to(Path(root))
            return True
        except ValueError:
            continue
    return False


def _allowed_paths_block() -> str:
    roots = _canonical_allowed_roots(utils.ALLOWED_PATHS)
    if not roots:
        return "Allowed filesystem roots: none configured."
    block = "Allowed filesystem roots:\n" + "\n".join(f"- {root}" for root in roots)
    off_limits = utils.app_code_prompt_block()
    return f"{block}\n\n{off_limits}" if off_limits else block


_CLAUDE_QUESTION_RULE = utils.question_tool_rule(
    "the AskUserQuestion tool", "AskUserQuestion takes up to four independent questions per call. "
).strip()


def _project_knowledge(store, meta) -> str:
    """Project instructions + memory text (Claude has no myharness_context tool)."""
    if store is None or getattr(meta, "kind", "project") == "chat":
        return ""
    try:
        import project_knowledge

        return project_knowledge.prompt_fragment(store, meta.project_id, "inline")
    except Exception:
        return ""


def build_system_prompt_append(meta, knowledge: str = "") -> str:
    if getattr(meta, "kind", "project") == "chat":
        return f"""You are running inside a local agent harness as a general-purpose assistant.
Answer clearly and directly; most questions need no tool at all.
MyHarness session id: {meta.id}. Local API: {utils.local_api_url()}

{_allowed_paths_block()}
{skill_registry.prompt_fragment()}

Rules:
- Read, write, modify, list, and search only inside the allowed filesystem roots above.
- Be concise: no verbose tool narration, no risk disclaimers, no unnecessary explanation.
- When the request is genuinely ambiguous and the readings lead to materially different answers,
  call {ASK_TOOL_QUALIFIED} with one question and wait, rather than guessing.
- {_CLAUDE_QUESTION_RULE}
"""
    return f"""You are running inside a local agent harness for coding sessions.
Context: project={meta.project_id}, task={meta.task_id}
MyHarness session id: {meta.id}. Local API: {utils.local_api_url()}

{_allowed_paths_block()}
{skill_registry.prompt_fragment()}

Rules:
- Read, write, modify, list, and search only inside the allowed filesystem roots above.
- Small, focused changes. Modify existing files; do NOT create new files unless the task requires them.
- Be concise: no verbose tool narration, no risk disclaimers, no unnecessary explanation.
- When the request is genuinely ambiguous and the readings lead to materially different work, call
  {ASK_TOOL_QUALIFIED} with one concrete question and wait for the answer rather than guessing. Ask
  again for each follow-up. Do not use it for anything you can settle by reading the code.
- {_CLAUDE_QUESTION_RULE}
- When you changed files or ran commands, end with a short summary: files changed, commands run,
  test result. Leave it out when you did neither.
{knowledge}"""


def build_prompt(user_prompt: str, context_summary: str | None = None) -> str:
    if not context_summary:
        return user_prompt
    return f"""Context carried over from a prior provider session (summarised):
{context_summary}

Don't redo completed work.

{user_prompt}
"""


ASK_TOOL_NAME = "ask_user"
ASK_SERVER_NAME = "harness"
# Fully-qualified name the CLI uses for a tool served by an in-process SDK
# server, which is what permission and allow-list matching sees.
ASK_TOOL_QUALIFIED = f"mcp__{ASK_SERVER_NAME}__{ASK_TOOL_NAME}"

ASK_TOOL_DESCRIPTION = (
    "Ask the user one clarifying question and wait for their answer. Use it when the request is "
    "genuinely ambiguous and the readings would lead to materially different work. Do not use it "
    "for questions you can answer by reading the code, or to ask permission to continue. Ask one "
    "question per call; call it again for follow-ups so each builds on the last answer."
)


# Claude Code's built-in multiple-choice question tool. The SDK hands it to
# can_use_tool; the answers must come back in updated_input, or Claude is told
# "The user did not answer the questions."
BUILTIN_ASK_TOOL = "AskUserQuestion"


async def answer_builtin_questions(tool_input: Any, ui) -> dict[str, Any] | None:
    """Ask each AskUserQuestion question through the harness; None if none answered.

    Returns the tool input with ``answers`` (question text -> answer) added,
    which is what Claude Code reads back as the user's choices.
    """
    ask = getattr(ui, "ask_user_question", None)
    questions = tool_input.get("questions") if isinstance(tool_input, Mapping) else None
    if not callable(ask) or not isinstance(questions, list):
        return None
    answers: dict[str, str] = {}
    for item in questions:
        if not isinstance(item, Mapping):
            continue
        question = str(item.get("question") or item.get("header") or "").strip()
        if not question:
            continue
        options = [
            str(option.get("label") if isinstance(option, Mapping) else option)
            for option in item.get("options") or []
            if (option.get("label") if isinstance(option, Mapping) else option)
        ]
        prompt = f"{question}\n\n(Choose one or more, separated by commas.)" if item.get("multiSelect") else question
        answer = await asyncio.to_thread(ask, prompt, options, True)
        if answer is not None and str(answer).strip():
            answers[question] = str(answer).strip()
    if not answers:
        return None
    return {**dict(tool_input), "answers": answers}


def _build_ask_server(ui, sdk, clock: IdleClock | None = None):
    """In-process MCP server exposing the harness question round-trip.

    Returns None for UIs that cannot ask questions, in which case the tool is
    not offered at all rather than being offered and always failing.
    """
    ask = getattr(ui, "ask_user_question", None)
    if not callable(ask):
        return None

    @sdk.tool(
        ASK_TOOL_NAME,
        ASK_TOOL_DESCRIPTION,
        {"question": str, "options": list},
    )
    async def ask_user(args: dict[str, Any]) -> dict[str, Any]:
        question = str(args.get("question", "")).strip()
        if not question:
            return {"content": [{"type": "text", "text": "ERROR: a question is required."}]}
        raw_options = args.get("options")
        options = [str(o) for o in raw_options if str(o).strip()] if isinstance(raw_options, list) else []
        with clock.waiting_for_user() if clock else contextlib.nullcontext():
            answer = await asyncio.to_thread(ask, question, options, True)
        text = (
            f"The user answered: {answer}"
            if answer is not None and str(answer).strip()
            else (
                "No answer: the user did not respond. Proceed on your best judgement "
                "and state the assumption you made."
            )
        )
        return {"content": [{"type": "text", "text": text}]}

    return sdk.create_sdk_mcp_server(name=ASK_SERVER_NAME, tools=[ask_user])


def _verbose(ui) -> bool:
    """Per-run verbosity, falling back to the global default."""
    run_settings = getattr(ui, "run_settings", {}) or {}
    value = run_settings.get("verbose_tools")
    return value if isinstance(value, bool) else utils.UI_VERBOSE_TOOLS


def _stream(ui, method_name: str, text: str) -> None:
    """Call an optional streaming hook; UIs without live streaming omit it."""
    hook = getattr(ui, method_name, None)
    if callable(hook):
        hook(text)


def _emit_stream_delta(ui, event: dict[str, Any]) -> None:
    """Forward one raw Anthropic stream event to the live answer or trace."""
    if not isinstance(event, dict) or event.get("type") != "content_block_delta":
        return
    delta = event.get("delta")
    if not isinstance(delta, dict):
        return
    kind = delta.get("type")
    if kind == "text_delta":
        text = delta.get("text")
        if isinstance(text, str) and text:
            _stream(ui, "show_assistant_delta", text)
    elif kind == "thinking_delta":
        thought = delta.get("thinking")
        if isinstance(thought, str) and thought:
            _stream(ui, "show_thinking_delta", thought)


def _tool_activity(name: str, tool_input: Any) -> tuple[str, str] | None:
    """(native-style tool name, one-line label) for a Claude tool call, or None.

    The labels feed the same live line and margin notes native tools use, so
    "Reading index.html" shows while Claude works. Calls whose own surfaces
    already cover them (subagents, the todo list, the ask tool) are skipped.
    """
    data = tool_input if isinstance(tool_input, Mapping) else {}

    def base(key: str, fallback: str) -> str:
        value = str(data.get(key) or "").rstrip("/\\")
        return os.path.basename(value) or fallback

    if name in ("Task", "TodoWrite", "ExitPlanMode", BUILTIN_ASK_TOOL) or name == ASK_TOOL_QUALIFIED:
        return None
    if name == "Bash":
        command = " ".join(str(data.get("command") or "").split())
        return "shell_run", f"Run: {command or 'a command'}"
    if name in ("Read", "NotebookRead"):
        return "file_read", f"Read {base('file_path', 'a file')}"
    if name == "Write":
        return "file_write", f"Write {base('file_path', 'a file')}"
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return "file_replace", f"Update {base('file_path', 'a file')}"
    if name == "Grep":
        return "content_search", f"Search {data.get('pattern') or 'the code'}"
    if name in ("Glob", "LS"):
        return "file_list", f"List {data.get('pattern') or data.get('path') or 'files'}"
    if name == "WebFetch":
        return "web_fetch", f"Fetch {data.get('url') or 'a page'}"
    if name == "WebSearch":
        return "WebSearch", f"Search the web: {data.get('query') or ''}".rstrip(": ")
    return name, name


# The SDK refuses any single line from the CLI over 1 MiB by default, and a
# tool result carrying a PDF, an image or a long file read passes that easily;
# the run then dies with "JSON message exceeded maximum buffer size".
_MAX_BUFFER_SIZE = 64 * 1024 * 1024

# A background task's last word: either message can carry it, and the CLI
# reports a killed task as "stopped" in one and "killed" in the other.
_TASK_DONE = {"completed", "failed", "stopped", "killed"}
# Once the last background task has ended after the result, the CLI answers its
# notification in a new turn. If that turn has not begun in this long, stop.
_FOLLOW_UP_GRACE_SECONDS = 120.0


def _task_event(message: Any) -> tuple[str, str] | None:
    """("started" | "done", task_id) for a background-task system message."""
    subtype = _field(message, "subtype", "")
    data = _field(message, "data", None)
    data = data if isinstance(data, dict) else {}
    task_id = str(data.get("task_id") or _field(message, "task_id", "") or "")
    if not task_id:
        return None
    if subtype == "task_started":
        return "started", task_id
    if subtype == "task_notification" and data.get("status") in _TASK_DONE:
        return "done", task_id
    if subtype == "task_updated":
        patch = data.get("patch")
        if isinstance(patch, dict) and patch.get("status") in _TASK_DONE:
            return "done", task_id
    return None


async def _messages_until_settled(client: Any, should_stop, on_waiting=None):
    """Yield a run's messages until a result arrives with no background task left.

    receive_response() ends at the first result, and leaving the client then
    ends the CLI along with every command the agent started in the background,
    so a check the agent promised to report on was killed unseen. While a task
    runs this keeps reading: when it ends the CLI hands Claude its notification
    in a new turn, and that turn's own result ends the run.
    """
    pending: set[str] = set()
    waiting = False
    stream = client.receive_messages().__aiter__()
    while True:
        try:
            if waiting and not pending:
                message = await asyncio.wait_for(stream.__anext__(), _FOLLOW_UP_GRACE_SECONDS)
            else:
                message = await stream.__anext__()
        except (StopAsyncIteration, asyncio.TimeoutError):
            return
        event = _task_event(message)
        if event is not None:
            kind, task_id = event
            if kind == "started":
                pending.add(task_id)
            else:
                pending.discard(task_id)
        yield message
        if message.__class__.__name__ == "ResultMessage":
            if not pending or should_stop():
                return
            if not waiting and on_waiting is not None:
                on_waiting(len(pending))
            waiting = True


_PATH_KEYS = ("file_path", "path", "notebook_path")


def protected_tool_paths(tool_name: str, tool_input: dict[str, Any], cwd: str) -> list[str]:
    """Paths a Claude tool call would touch that agent tools may never use
    (the application's own code, settings and credentials; see
    utils.is_protected_path)."""
    hits: list[str] = []
    for key in _PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            path = value if os.path.isabs(os.path.expanduser(value)) else os.path.join(cwd, value)
            if utils.is_protected_path(os.path.expanduser(path)):
                hits.append(value)
    pattern = tool_input.get("pattern")
    if tool_name == "Glob" and isinstance(pattern, str) and os.path.isabs(pattern):
        base = pattern.split("*", 1)[0]
        if base and utils.is_protected_path(base):
            hits.append(pattern)
    if tool_name == "Bash" and isinstance(tool_input.get("command"), str):
        hits += utils.shell_protected_paths(tool_input["command"], cwd)
    return list(dict.fromkeys(hits))


def code_guard_hooks(sdk, workspace: str) -> dict[str, Any]:
    """A PreToolUse hook refusing protected paths. Hooks run for every tool
    call, even those the permission mode allows without asking, which
    can_use_tool never sees."""

    async def guard(hook_input, tool_use_id, context):
        tool_input = hook_input.get("tool_input") or {}
        cwd = hook_input.get("cwd") or workspace
        hits = protected_tool_paths(hook_input.get("tool_name") or "", tool_input, cwd)
        if not hits:
            return {}
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": utils.protected_denied(", ".join(hits)),
        }}

    return {"PreToolUse": [sdk.HookMatcher(hooks=[guard])]}


def _permission_mode_for(approval_mode: str) -> str:
    configured = (utils.CLAUDE_AGENT_PERMISSION_MODE or "").strip()
    if configured:
        return configured
    return {
        "auto_approve": "bypassPermissions",
        "shell_only": "acceptEdits",
        "always_ask": "default",
    }.get(approval_mode, "acceptEdits")


# Tools that never need an approval round-trip when the harness gates calls.
_READ_ONLY_TOOLS = {
    "Read", "Glob", "Grep", "WebSearch", "WebFetch", "TodoWrite", "Task",
    "NotebookRead", "ListMcpResourcesTool", "ReadMcpResourceTool",
}
# What an /aside may use: reading only. Task could start subagents that write,
# and TodoWrite would change the thread's plan.
_ASIDE_TOOLS = _READ_ONLY_TOOLS - {"Task", "TodoWrite"}


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _message_blocks(message: Any) -> list[Any]:
    content = _field(message, "content", [])
    if isinstance(content, (list, tuple)):
        return list(content)
    return [content] if content else []


def _block_name(block: Any) -> str:
    return str(_field(block, "name", "") or "")


def _is_task_tool(name: str) -> bool:
    return name.rsplit("__", 1)[-1] in {"Task", "Agent"}


def _task_details(block: Any) -> tuple[str, str, str, dict[str, Any]]:
    raw_input = _field(block, "input", {})
    task_input = dict(raw_input) if isinstance(raw_input, Mapping) else {}
    task = ""
    for key in ("prompt", "task", "description"):
        value = task_input.get(key)
        if value:
            task = str(value).strip()
            break
    role = ""
    for key in ("subagent_type", "agent_type", "role", "name"):
        value = task_input.get(key)
        if value:
            role = str(value).strip()
            break
    tool_id = str(
        _field(block, "id", None)
        or _field(block, "tool_use_id", None)
        or ""
    ).strip()
    return tool_id, task, role, task_input


def _slug(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")
    return value[:48] or "agent"


def _emit_agent_event(ui, event: dict[str, Any]) -> None:
    """Call optional ``ui.show_agent_event(event: dict[str, Any])`` hook."""
    hook = getattr(ui, "show_agent_event", None)
    if callable(hook):
        try:
            parameters = inspect.signature(hook).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "action" in parameters and "data" in parameters:
            hook(event["action"], event)
        else:
            hook(event)


class _ClaudeAgentTree:
    def __init__(self, ui):
        self._ui = ui
        self._sequence = 0
        self._tasks: dict[str, dict[str, Any]] = {}
        self._active: set[str] = set()

    def _new_id(self) -> str:
        self._sequence += 1
        return f"claude-agent-{self._sequence}"

    def _parent(self, parent_tool_use_id: str | None) -> tuple[str, str]:
        parent = self._tasks.get(parent_tool_use_id or "")
        if parent:
            return parent["agent_id"], parent["agent_path"]
        return "root", "/root"

    def _event(self, action: str, node: dict[str, Any], **extra: Any) -> None:
        event = {
            "provider": CLAUDE_PROVIDER_ID,
            "action": action,
            "agent_id": node["agent_id"],
            "parent_id": node["parent_id"],
            "agent_path": node["agent_path"],
            "status": node["status"],
            "tool_use_id": node.get("tool_use_id"),
        }
        event.update({key: value for key, value in extra.items() if value is not None})
        _emit_agent_event(self._ui, event)

    def start(
        self,
        tool_id: str,
        parent_tool_use_id: str | None,
        task: str = "",
        role: str = "",
        task_input: dict[str, Any] | None = None,
    ) -> str:
        tool_id = tool_id or self._new_id()
        existing = self._tasks.get(tool_id)
        if existing:
            if task and not existing.get("task"):
                existing["task"] = task
            if role and not existing.get("role"):
                existing["role"] = role
            return existing["agent_id"]
        parent_id, parent_path = self._parent(parent_tool_use_id)
        agent_id = tool_id
        label = _slug(role or task[:48] or agent_id)
        siblings = [node for node in self._tasks.values() if node["parent_id"] == parent_id]
        if any(node["agent_path"].rsplit("/", 1)[-1] == label for node in siblings):
            label = f"{label}-{len(siblings) + 1}"
        node = {
            "agent_id": agent_id,
            "parent_id": parent_id,
            "parent_tool_use_id": parent_tool_use_id,
            "agent_path": f"{parent_path}/{label}",
            "tool_use_id": tool_id,
            "task": task,
            "role": role,
            "input": task_input or {},
            "status": "running",
        }
        self._tasks[tool_id] = node
        self._active.add(tool_id)
        self._event("started", node, task=task, role=role)
        return agent_id

    def update(self, tool_id: str, task: str = "", role: str = "") -> None:
        node = self._tasks.get(tool_id)
        if not node:
            return
        changed = False
        if task and not node.get("task"):
            node["task"] = task
            changed = True
        if role and not node.get("role"):
            node["role"] = role
            changed = True
        if changed:
            self._event("updated", node, task=node.get("task"), role=node.get("role"))

    def finish(self, tool_id: str, failed: bool = False, result: Any = None) -> None:
        node = self._tasks.get(tool_id)
        if not node or tool_id not in self._active:
            return
        node["status"] = "failed" if failed else "completed"
        self._active.discard(tool_id)
        self._event("failed" if failed else "completed", node, result=result)

    def observe_tool_use(self, block: Any, parent_tool_use_id: str | None) -> None:
        name = _block_name(block)
        if not _is_task_tool(name):
            return
        tool_id, task, role, task_input = _task_details(block)
        self.start(tool_id, parent_tool_use_id, task, role, task_input)

    def observe_tool_result(self, block: Any) -> None:
        tool_id = str(
            _field(block, "tool_use_id", None)
            or _field(block, "toolUseId", None)
            or ""
        ).strip()
        if not tool_id:
            return
        failed = bool(
            _field(block, "is_error", False)
            or _field(block, "isError", False)
            or _field(block, "error", False)
        )
        self.finish(tool_id, failed, _field(block, "content", None))

    def observe_message(self, message: Any) -> None:
        parent_tool_use_id = _field(message, "parent_tool_use_id", None)
        for block in _message_blocks(message):
            self.observe_tool_use(block, parent_tool_use_id)
            if str(_field(block, "type", "") or "") in {"tool_result", "toolResult"}:
                self.observe_tool_result(block)
        result = _field(message, "tool_use_result", None)
        if isinstance(result, Mapping):
            self.observe_tool_result(result)

    def observe_stream(self, event: Any, parent_tool_use_id: str | None = None) -> None:
        if not isinstance(event, Mapping):
            return
        content_block = event.get("content_block")
        if event.get("type") == "content_block_start" and content_block is not None:
            parent = parent_tool_use_id or event.get("parent_tool_use_id")
            self.observe_tool_use(content_block, parent)
            if str(_field(content_block, "type", "") or "") in {"tool_result", "toolResult"}:
                self.observe_tool_result(content_block)
        elif event.get("type") in {"tool_result", "toolResult"}:
            self.observe_tool_result(event)

    def observe_result(self, message: Any) -> None:
        parent_tool_use_id = _field(message, "parent_tool_use_id", None)
        if parent_tool_use_id:
            self.finish(
                parent_tool_use_id,
                bool(_field(message, "is_error", False)),
                _field(message, "result", None),
            )

    def progress(self, parent_tool_use_id: str | None, action: str, **extra: Any) -> None:
        """A progress line for the subagent running under ``parent_tool_use_id``.

        No "status" field: what a child is doing is not a change of its state.
        """
        node = self._tasks.get(str(parent_tool_use_id or ""))
        if not node:
            return
        event = {
            "provider": CLAUDE_PROVIDER_ID,
            "action": action,
            "agent_id": node["agent_id"],
            "agent_path": node["agent_path"],
        }
        event.update({key: value for key, value in extra.items() if value is not None})
        _emit_agent_event(self._ui, event)

    def source_for(self, context: Any) -> dict[str, Any]:
        parent_tool_use_id = _field(context, "parent_tool_use_id", None)
        tool_use_id = _field(context, "tool_use_id", None)
        node = self._tasks.get(str(parent_tool_use_id or ""))
        source = {
            "provider": CLAUDE_PROVIDER_ID,
            "agent_id": node["agent_id"] if node else "root",
            "agent_path": node["agent_path"] if node else "/root",
        }
        if parent_tool_use_id:
            source["parent_tool_use_id"] = str(parent_tool_use_id)
        if tool_use_id:
            source["tool_use_id"] = str(tool_use_id)
        for key in ("agent_id", "agent_path"):
            value = _field(context, key, None)
            if value:
                source[key] = str(value)
        return source

    def interrupt_all(self) -> None:
        for tool_id in list(self._active):
            node = self._tasks[tool_id]
            node["status"] = "interrupted"
            self._active.discard(tool_id)
            self._event("interrupted", node)


def _request_approval(ui, tool_name: str, detail: str, source: dict[str, Any]) -> bool:
    """Use ``request_approval_for_agent`` when available, then legacy approval."""
    hook = getattr(ui, "request_approval_for_agent", None)
    if callable(hook):
        return bool(hook(tool_name, detail, None, source))
    hook = ui.request_approval
    try:
        parameters = inspect.signature(hook).parameters
    except (TypeError, ValueError):
        parameters = {}
    if "source_agent" in parameters:
        return bool(hook(tool_name, detail, None, source_agent=source.get("agent_path")))
    if "source" in parameters:
        return bool(hook(tool_name, detail, None, source=source))
    return bool(hook(tool_name, detail, None))


class ClaudeAgentProvider:
    def __init__(
        self,
        model: str | None = None,
        timeout_seconds: int = 1800,
        max_turns: int | None = None,
        allowed_roots: list[str] | None = None,
        approval_mode: str = "auto_approve",
        cli_path: str | None = None,
        reasoning_effort: str | None = None,
    ):
        self.model = model or None
        self.timeout_seconds = timeout_seconds
        self.max_turns = max_turns if max_turns and max_turns > 0 else None
        self.allowed_roots = _canonical_allowed_roots(allowed_roots or [])
        self.approval_mode = approval_mode
        self.cli_path = cli_path or None
        self.reasoning_effort = reasoning_effort or None

    async def aside(self, meta, question: str, workspace: str) -> tuple[str, list[dict[str, Any]]]:
        """Answer an /aside on a fork of the thread's Claude session.

        ``fork_session`` resumes the session under a new id, so the thread
        keeps resuming the original and never sees the question or answer.
        Only reading tools are allowed: no edits, no shell, and no Task or
        TodoWrite, which could start writing subagents or change the plan.
        Returns the answer and the usage records for the ledger.
        """
        import claude_agent_sdk
        from claude_agent_sdk import (
            AssistantMessage,
            ClaudeAgentOptions,
            ClaudeSDKClient,
            PermissionResultAllow,
            PermissionResultDeny,
            ResultMessage,
            TextBlock,
        )

        session_id = (meta.claude_state or {}).get("session_id")
        if not session_id:
            raise RuntimeError("This thread has no Claude conversation yet to ask about.")
        workspace_path = Path(workspace).expanduser().resolve()

        async def read_only(tool_name: str, tool_input: dict[str, Any], context):
            if tool_name in _ASIDE_TOOLS:
                return PermissionResultAllow()
            return PermissionResultDeny(message="An aside is read-only; answer from what you can read.")

        options = ClaudeAgentOptions(
            cwd=str(workspace_path),
            model=self.model,
            effort=self.reasoning_effort,
            permission_mode="default",
            resume=session_id,
            fork_session=True,
            add_dirs=[r for r in self.allowed_roots if r != str(workspace_path)],
            max_turns=self.max_turns,
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": build_system_prompt_append(meta),
            },
            cli_path=self.cli_path,
            can_use_tool=read_only,
            setting_sources=[],
            max_buffer_size=_MAX_BUFFER_SIZE,
            hooks=code_guard_hooks(claude_agent_sdk, str(workspace_path)),
        )
        texts: list[str] = []
        result_msg = None
        async with asyncio.timeout(self.timeout_seconds):
            async with ClaudeSDKClient(options=options) as client:
                await client.query(question)
                async for message in client.receive_response():
                    if isinstance(message, AssistantMessage):
                        for block in message.content:
                            if isinstance(block, TextBlock) and block.text.strip():
                                texts.append(block.text)
                    elif isinstance(message, ResultMessage):
                        result_msg = message
        answer = str(_field(result_msg, "result", "") or "").strip() or (texts[-1].strip() if texts else "")
        if result_msg is not None and _field(result_msg, "is_error", False) and not answer:
            raise RuntimeError("Claude could not answer the aside.")
        return answer, (claude_usage_metrics(result_msg) if result_msg is not None else [])

    async def run(
        self,
        meta,
        user_prompt: str,
        workspace: str,
        ui,
        cancel_event: threading.Event,
        store,
        display_prompt: str | None = None,
        display_images: list[dict] | None = None,
    ) -> None:
        try:
            import claude_agent_sdk as sdk
            from claude_agent_sdk import (
                AssistantMessage,
                ClaudeAgentOptions,
                ClaudeSDKClient,
                PermissionResultAllow,
                PermissionResultDeny,
                ResultMessage,
                StreamEvent,
                SystemMessage,
                TextBlock,
                ThinkingBlock,
                ToolUseBlock,
            )
        except ImportError as exc:
            ui.show_error(
                "The claude-agent-sdk package is not installed in this environment. "
                f"Install it with: pip install claude-agent-sdk ({exc})"
            )
            return

        user_prompt = user_prompt.strip()
        if not user_prompt:
            ui.show_error("Empty prompt.")
            return

        workspace_path = Path(workspace).expanduser().resolve()
        if not workspace_path.is_dir():
            ui.show_error(f"Workspace is not a directory: {workspace_path}")
            return
        if self.allowed_roots and not _path_is_within(workspace_path, self.allowed_roots):
            ui.show_error(f"Workspace {workspace_path} is not within allowed paths.")
            return

        claude_state = dict(meta.claude_state) if meta.claude_state else {}
        pending_summary = claude_state.pop("pending_context_summary", None)
        resume_session_id = claude_state.get("session_id")
        prompt = build_prompt(user_prompt, context_summary=pending_summary)
        if pending_summary:
            meta.claude_state = claude_state
            store.update_session(meta)

        run_started_at = time.perf_counter()
        verbose = _verbose(ui)
        permission_mode = _permission_mode_for(self.approval_mode)
        agent_tree = _ClaudeAgentTree(ui)
        clock = IdleClock(self.timeout_seconds)
        ask_server = _build_ask_server(ui, sdk, clock)
        # Registering the server is enough to make the tool callable; it is
        # auto-approved in can_use_tool below rather than through allowed_tools,
        # which would shadow that callback for every tool it names.
        ask_options: dict[str, Any] = (
            {"mcp_servers": {ASK_SERVER_NAME: ask_server}} if ask_server is not None else {}
        )
        streaming = any(
            callable(getattr(ui, hook, None))
            for hook in ("show_assistant_delta", "show_thinking_delta")
        )

        async def can_use_tool(tool_name: str, tool_input: dict[str, Any], context):
            # Harness-level approval gate; only consulted for calls the SDK
            # does not auto-allow under the active permission mode.
            if tool_name == BUILTIN_ASK_TOOL:
                # Its own confirmation, like ask_user: put the questions to the
                # user and hand their answers back instead of an approval prompt.
                with clock.waiting_for_user():
                    answered = await answer_builtin_questions(tool_input, ui)
                return PermissionResultAllow(updated_input=answered) if answered else PermissionResultAllow()
            if tool_name in _READ_ONLY_TOOLS or tool_name == ASK_TOOL_QUALIFIED:
                # Asking the user a question is its own confirmation; gating it
                # behind an approval would make them click before they answer.
                return PermissionResultAllow()
            if self.approval_mode == "shell_only" and tool_name != "Bash":
                return PermissionResultAllow()
            detail = json.dumps(tool_input, indent=2, ensure_ascii=False)
            source = agent_tree.source_for(context)
            with clock.waiting_for_user():
                approved = await asyncio.to_thread(
                    _request_approval, ui, tool_name, detail, source
                )
            if approved:
                return PermissionResultAllow()
            return PermissionResultDeny(message="The user declined this tool call.")

        async def answer_questions_only(tool_name: str, tool_input: dict[str, Any], context):
            if tool_name == BUILTIN_ASK_TOOL:
                with clock.waiting_for_user():
                    answered = await answer_builtin_questions(tool_input, ui)
                if answered:
                    return PermissionResultAllow(updated_input=answered)
            return PermissionResultAllow()

        options = ClaudeAgentOptions(
            cwd=str(workspace_path),
            model=self.model,
            effort=self.reasoning_effort,
            permission_mode=permission_mode,
            resume=resume_session_id,
            add_dirs=[r for r in self.allowed_roots if r != str(workspace_path)],
            max_turns=self.max_turns,
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": build_system_prompt_append(meta, _project_knowledge(store, meta)),
            },
            cli_path=self.cli_path,
            # bypassPermissions skips approvals, but AskUserQuestion still needs
            # its answers collected: that callback allows everything else as-is.
            can_use_tool=can_use_tool if permission_mode not in ("bypassPermissions",) else answer_questions_only,
            setting_sources=[],
            hooks=code_guard_hooks(sdk, str(workspace_path)),
            include_partial_messages=streaming,
            max_buffer_size=_MAX_BUFFER_SIZE,
            **ask_options,
        )

        ui.show_user_message(display_prompt if display_prompt is not None else user_prompt, display_images)
        if _verbose(ui):
            # The live line already says "Thinking with Claude…" while it starts.
            ui.show_status("Starting Claude run…" if not resume_session_id else "Resuming Claude session…")

        final_texts: list[str] = []
        result_msg = None
        interrupt_requested = False

        try:
            async with asyncio.timeout(self.timeout_seconds) as run_timeout:
                clock.bind(run_timeout)
                async with ClaudeSDKClient(options=options) as client:
                    async def watch_cancel():
                        nonlocal interrupt_requested
                        while not cancel_event.is_set():
                            await asyncio.sleep(0.3)
                        interrupt_requested = True
                        try:
                            await client.interrupt()
                        except Exception:
                            pass

                    cancel_task = asyncio.create_task(watch_cancel())
                    try:
                        announced: dict[str, tuple[str, str, str]] = {}

                        def announce(call_id, name, tool_input, status):
                            """Show one tool call on the live line, once per change."""
                            info = _tool_activity(str(name or ""), tool_input)
                            hook = getattr(ui, "show_provider_tool", None)
                            if info is None or not callable(hook) or not call_id:
                                return False
                            entry = (info[0], info[1], status)
                            if announced.get(call_id) != entry:
                                announced[call_id] = entry
                                hook(info[0], info[1], status, str(call_id))
                            return True

                        try:
                            account = _public_account(await client.get_server_info())
                            if account:
                                _remember_account(account=account)
                        except Exception:
                            pass
                        await client.query(prompt)

                        def background_wait(count: int) -> None:
                            ui.show_status(
                                f"Waiting for {count} background task{'s' if count != 1 else ''} "
                                "Claude started, so it can report the result."
                            )

                        async for message in _messages_until_settled(
                            client,
                            lambda: interrupt_requested or cancel_event.is_set(),
                            background_wait,
                        ):
                            clock.touch()
                            if isinstance(message, AssistantMessage):
                                parent_tool_use_id = _field(message, "parent_tool_use_id", None)
                                if parent_tool_use_id:
                                    # A subagent's (Task's) turn: its words are its report to
                                    # the parent, not the answer, and its tool calls are its own.
                                    for block in message.content:
                                        agent_tree.observe_tool_use(block, parent_tool_use_id)
                                        if isinstance(block, ToolUseBlock) and not _is_task_tool(block.name):
                                            activity = _tool_activity(block.name, block.input)
                                            agent_tree.progress(
                                                parent_tool_use_id, "tool_call",
                                                tool=activity[0] if activity else block.name,
                                                text=activity[1] if activity else block.name,
                                                tool_use_id=_field(block, "id", None),
                                            )
                                    continue
                                for block in message.content:
                                    agent_tree.observe_tool_use(block, parent_tool_use_id)
                                    if isinstance(block, TextBlock) and block.text.strip():
                                        final_texts.append(block.text)
                                        ui.show_assistant_markdown(block.text)
                                    elif isinstance(block, ThinkingBlock):
                                        thought = getattr(block, "thinking", "") or ""
                                        if thought.strip():
                                            ui.show_thinking(thought)
                                    elif isinstance(block, ToolUseBlock):
                                        shown = announce(
                                            _field(block, "id", ""), block.name, block.input, "running"
                                        )
                                        if not verbose or (
                                            shown and block.name in ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit")
                                        ):
                                            continue
                                        if block.name == "Bash":
                                            ui.show_codex_command(
                                                str((block.input or {}).get("command", "")), "running"
                                            )
                                        elif block.name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                                            ui.show_codex_file_change(
                                                str((block.input or {}).get("file_path", "")), block.name.lower()
                                            )
                                        else:
                                            ui.show_codex_item(
                                                f"claude_tool:{block.name}",
                                                {"name": block.name, "input": block.input},
                                            )
                            elif isinstance(message, StreamEvent):
                                stream_parent = _field(message, "parent_tool_use_id", None)
                                agent_tree.observe_stream(message.event, stream_parent)
                                if stream_parent:
                                    # A subagent's tokens stay out of the live answer.
                                    continue
                                _emit_stream_delta(ui, message.event)
                                started = message.event if isinstance(message.event, dict) else {}
                                started_block = started.get("content_block")
                                if (
                                    started.get("type") == "content_block_start"
                                    and isinstance(started_block, dict)
                                    and started_block.get("type") == "tool_use"
                                ):
                                    # The call is announced as soon as Claude starts it,
                                    # before its input (and any long file) is complete.
                                    announce(started_block.get("id"), started_block.get("name"), {}, "running")
                            elif message.__class__.__name__ == "UserMessage":
                                agent_tree.observe_message(message)
                                content = _field(message, "content", None)
                                for block in content if isinstance(content, (list, tuple)) else []:
                                    call_id = _field(block, "tool_use_id", "")
                                    if call_id in announced:
                                        tool, label, _status = announced[call_id]
                                        status = "failed" if _field(block, "is_error", False) else "completed"
                                        announced[call_id] = (tool, label, status)
                                        ui.show_provider_tool(tool, label, status, str(call_id))
                            elif isinstance(message, SystemMessage):
                                if message.subtype == "init":
                                    _remember_account(api_key_source=(message.data or {}).get("apiKeySource"))
                                    session_id = (message.data or {}).get("session_id")
                                    if session_id:
                                        claude_state.update({"session_id": session_id})
                                        meta.claude_state = claude_state
                                        store.update_session(meta)
                                elif verbose:
                                    ui.show_codex_item(f"claude_system:{message.subtype}", message.data or {})
                            elif message.__class__.__name__ == "RateLimitEvent":
                                _remember_rate_limit(message)
                            elif isinstance(message, ResultMessage):
                                agent_tree.observe_result(message)
                                result_msg = message
                    finally:
                        cancel_task.cancel()
        except asyncio.TimeoutError:
            agent_tree.interrupt_all()
            minutes = max(1, round(self.timeout_seconds / 60))
            ui.show_error(
                f"Claude made no progress for {minutes} minutes, so the run was stopped. "
                "Send a message in this thread to continue where it left off."
            )
            return
        except Exception as exc:
            if interrupt_requested or cancel_event.is_set():
                agent_tree.interrupt_all()
                ui.show_error("Claude run cancelled.")
                return
            raise ClaudeAgentRunError(str(exc)) from exc

        if interrupt_requested or cancel_event.is_set():
            agent_tree.interrupt_all()
            ui.show_error("Claude run cancelled.")
            return

        final_text = "\n\n".join(t.strip() for t in final_texts if t.strip())
        if result_msg is not None:
            if result_msg.session_id:
                claude_state.update({"session_id": result_msg.session_id})
                meta.claude_state = claude_state
                store.update_session(meta)
            if result_msg.is_error:
                ui.show_error(f"Claude run failed: {result_msg.result or result_msg.subtype}")
            if not final_text and result_msg.result:
                final_text = str(result_msg.result)
                ui.show_assistant_markdown(final_text)
            for metrics in claude_usage_metrics(result_msg):
                ui.show_api_metrics(metrics)

        self._update_summary(meta, user_prompt, final_text, store)
        if _verbose(ui):
            ui.show_status(f"Claude run completed in {time.perf_counter() - run_started_at:.1f}s.")
        ui.show_agent_finished("completed")

    def _update_summary(self, meta, user_prompt: str, final_text: str, store) -> None:
        previous = store.load_codex_summary(meta.id) or {}
        summary = {
            "project_id": meta.project_id,
            "task_id": meta.task_id,
            "session_id": meta.id,
            "working_summary": previous.get("working_summary", "Claude coding session managed by the harness."),
            "last_user_prompt": user_prompt[-4000:],
            "last_assistant_final": final_text[-4000:],
            "claude_session_id": (meta.claude_state or {}).get("session_id"),
            "provider": CLAUDE_PROVIDER_ID,
            "message_count": meta.message_count,
        }
        store.write_codex_summary(meta.id, summary)
