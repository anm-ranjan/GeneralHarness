import asyncio
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "backend" / "agent"
if str(AGENT) not in sys.path:
    sys.path.insert(0, str(AGENT))

import claude_agent_provider as provider_module


class FakeUI:
    def __init__(self, run_settings=None):
        self.assistant = []
        self.errors = []
        self.finished = []
        self.thinking = []
        self.thinking_deltas = []
        self.assistant_deltas = []
        self.agent_events = []
        self.tools = []
        self.run_settings = run_settings or {}

    def show_user_message(self, *_args):
        pass

    def show_status(self, *_args):
        pass

    def show_error(self, text):
        self.errors.append(text)

    def show_assistant_markdown(self, text):
        self.assistant.append(text)

    def show_agent_finished(self, reason):
        self.finished.append(reason)

    def show_thinking(self, text):
        self.thinking.append(text)

    def show_thinking_delta(self, text):
        self.thinking_deltas.append(text)

    def show_assistant_delta(self, text):
        self.assistant_deltas.append(text)

    def show_api_metrics(self, *_args):
        pass

    def show_codex_command(self, *_args):
        pass

    def show_provider_tool(self, tool, label, status, call_id=""):
        self.tools.append((tool, label, status, call_id))

    def show_codex_file_change(self, *_args):
        pass

    def show_codex_item(self, *_args):
        pass

    def request_approval(self, *_args):
        return True

    def show_agent_event(self, event):
        self.agent_events.append(event)


class FakeStore:
    def __init__(self):
        self.updated = []
        self.summary = None

    def update_session(self, meta):
        self.updated.append(dict(meta.claude_state))

    def load_codex_summary(self, _session_id):
        return {}

    def write_codex_summary(self, _session_id, summary):
        self.summary = summary


def fake_sdk(captured):
    module = types.ModuleType("claude_agent_sdk")

    class ClaudeAgentOptions:
        def __init__(self, **kwargs):
            captured["options"] = kwargs

    class HookMatcher:
        def __init__(self, matcher=None, hooks=None, timeout=None):
            self.matcher = matcher
            self.hooks = hooks or []

    class TextBlock:
        def __init__(self, text):
            self.text = text

    class ThinkingBlock:
        def __init__(self, thinking=""):
            self.thinking = thinking

    class ToolUseBlock:
        pass

    class AssistantMessage:
        def __init__(self, content):
            self.content = content

    class StreamEvent:
        def __init__(self, event):
            self.event = event

    class SystemMessage:
        def __init__(self, subtype, data):
            self.subtype = subtype
            self.data = data

    class ResultMessage:
        def __init__(self):
            self.session_id = "claude-result-session"
            self.is_error = False
            self.result = ""
            self.subtype = "success"
            self.usage = {"input_tokens": 3}

    class SdkMcpTool:
        def __init__(self, name, description, input_schema, handler):
            self.name = name
            self.description = description
            self.input_schema = input_schema
            self.handler = handler

    def tool(name, description, input_schema):
        def decorate(handler):
            return SdkMcpTool(name, description, input_schema, handler)
        return decorate

    def create_sdk_mcp_server(name, version="1.0.0", tools=None):
        server = {"name": name, "tools": {t.name: t for t in (tools or [])}}
        captured["mcp_server"] = server
        return server

    class PermissionResultAllow:
        pass

    class PermissionResultDeny:
        def __init__(self, message=""):
            self.message = message

    class ClaudeSDKClient:
        def __init__(self, options):
            captured["client_options"] = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def query(self, prompt):
            captured["prompt"] = prompt

        async def interrupt(self):
            captured["interrupted"] = True

        async def receive_response(self):
            yield SystemMessage("init", {"session_id": "claude-init-session"})
            for event in captured.get("stream_events", []):
                yield StreamEvent(event)
            yield AssistantMessage(captured.get("blocks") or [TextBlock("Completed work.")])
            for extra in captured.get("extra_messages", []):
                yield extra
            yield ResultMessage()

        receive_messages = receive_response

    for value in (
        AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher, PermissionResultAllow,
        PermissionResultDeny, ResultMessage, StreamEvent, SystemMessage, TextBlock,
        ThinkingBlock, ToolUseBlock, tool, create_sdk_mcp_server,
    ):
        setattr(module, value.__name__, value)
    return module


class ClaudeAgentProviderTests(unittest.TestCase):
    def test_claude_task_events_keep_nested_parent_relationships(self):
        ui = FakeUI()
        tree = provider_module._ClaudeAgentTree(ui)
        tree.observe_tool_use(
            SimpleNamespace(
                id="task_review",
                name="Task",
                input={"description": "Review the change", "subagent_type": "reviewer"},
            ),
            None,
        )
        tree.observe_stream(
            {
                "type": "content_block_start",
                "content_block": {
                    "type": "tool_use",
                    "id": "task_check",
                    "name": "Task",
                    "input": {"prompt": "Check the tests", "name": "tester"},
                },
            },
            "task_review",
        )
        tree.observe_tool_result(SimpleNamespace(
            tool_use_id="task_check", is_error=False, content="Tests pass."
        ))

        self.assertEqual(
            [(event["action"], event["agent_id"], event["parent_id"]) for event in ui.agent_events],
            [
                ("started", "task_review", "root"),
                ("started", "task_check", "task_review"),
                ("completed", "task_check", "task_review"),
            ],
        )
        self.assertEqual(ui.agent_events[1]["agent_path"], "/root/reviewer/tester")

    def test_child_approval_hook_receives_sdk_agent_source(self):
        class ApprovalUI(FakeUI):
            def request_approval_for_agent(self, tool_name, args_json, diff_preview, source):
                self.approval = (tool_name, args_json, diff_preview, source)
                return True

        ui = ApprovalUI()
        tree = provider_module._ClaudeAgentTree(ui)
        tree.start("task_review", None, "Review", "reviewer")
        source = tree.source_for(SimpleNamespace(
            parent_tool_use_id="task_review", tool_use_id="tool_write"
        ))

        self.assertTrue(provider_module._request_approval(ui, "Write", "{}", source))
        self.assertEqual(ui.approval[3]["agent_id"], "task_review")
        self.assertEqual(ui.approval[3]["agent_path"], "/root/reviewer")
        self.assertEqual(ui.approval[3]["tool_use_id"], "tool_write")

    def test_permission_mode_derives_from_harness_setting(self):
        with patch.object(provider_module.utils, "CLAUDE_AGENT_PERMISSION_MODE", ""):
            self.assertEqual(provider_module._permission_mode_for("always_ask"), "default")
            self.assertEqual(provider_module._permission_mode_for("shell_only"), "acceptEdits")
            self.assertEqual(provider_module._permission_mode_for("auto_approve"), "bypassPermissions")

    def test_run_forwards_binary_builds_options_and_persists_resume_state(self):
        captured = {}
        store = FakeStore()
        ui = FakeUI()
        meta = SimpleNamespace(
            id="ses_claude",
            project_id="project",
            task_id="task",
            kind="project",
            message_count=1,
            claude_state={"pending_context_summary": "Prior completed work."},
        )
        with tempfile.TemporaryDirectory() as tmp:
            sdk = fake_sdk(captured)
            with (
                patch.dict(sys.modules, {"claude_agent_sdk": sdk}),
                patch.object(provider_module.utils, "UI_VERBOSE_TOOLS", False),
                patch.object(provider_module.utils, "CLAUDE_AGENT_PERMISSION_MODE", ""),
            ):
                provider = provider_module.ClaudeAgentProvider(
                    model="claude-test",
                    reasoning_effort="medium",
                    timeout_seconds=30,
                    max_turns=7,
                    allowed_roots=[tmp],
                    approval_mode="always_ask",
                    cli_path="/custom/bin/claude",
                )
                asyncio.run(provider.run(
                    meta=meta,
                    user_prompt="Continue",
                    workspace=tmp,
                    ui=ui,
                    cancel_event=threading.Event(),
                    store=store,
                ))

        options = captured["options"]
        self.assertEqual(options["cli_path"], "/custom/bin/claude")
        self.assertEqual(options["model"], "claude-test")
        self.assertEqual(options["effort"], "medium")
        # Every tool call passes the app-code guard, whatever the permission mode.
        self.assertEqual(len(options["hooks"]["PreToolUse"][0].hooks), 1)
        self.assertEqual(options["max_turns"], 7)
        # A tool result over the SDK's 1 MiB default must not end the run.
        self.assertGreater(options["max_buffer_size"], 1024 * 1024)
        self.assertEqual(options["permission_mode"], "default")
        self.assertIn("Prior completed work.", captured["prompt"])
        self.assertEqual(meta.claude_state["session_id"], "claude-result-session")
        self.assertEqual(ui.assistant, ["Completed work."])
        self.assertEqual(ui.finished, ["completed"])
        self.assertEqual(store.summary["provider"], provider_module.CLAUDE_PROVIDER_ID)
        self.assertTrue(options["include_partial_messages"])

    def _run_with(self, captured, ui, tmp):
        store = FakeStore()
        meta = SimpleNamespace(
            id="ses_claude", project_id="project", task_id="task", kind="project",
            message_count=1, claude_state={},
        )
        with (
            patch.dict(sys.modules, {"claude_agent_sdk": captured["sdk"]}),
            patch.object(provider_module.utils, "CLAUDE_AGENT_PERMISSION_MODE", ""),
        ):
            provider = provider_module.ClaudeAgentProvider(
                timeout_seconds=30, allowed_roots=[tmp], approval_mode="always_ask",
            )
            asyncio.run(provider.run(
                meta=meta, user_prompt="Continue", workspace=tmp, ui=ui,
                cancel_event=threading.Event(), store=store,
            ))

    def test_tool_calls_show_on_the_live_line_even_when_not_verbose(self):
        captured = {}
        sdk = captured["sdk"] = fake_sdk(captured)

        def use(call_id, name, tool_input):
            block = sdk.ToolUseBlock()
            block.id, block.name, block.input = call_id, name, tool_input
            return block

        class UserMessage:
            def __init__(self, *results):
                self.content = [SimpleNamespace(tool_use_id=i, is_error=bad) for i, bad in results]

        captured["stream_events"] = [
            {"type": "content_block_start", "content_block": {"type": "tool_use", "id": "w1", "name": "Write", "input": {}}},
        ]
        captured["blocks"] = [
            use("r1", "Read", {"file_path": "/archive/app/index.html"}),
            use("w1", "Write", {"file_path": "/archive/app/index.html"}),
            use("t1", "Task", {"description": "helper"}),
            sdk.TextBlock("Done."),
        ]
        captured["extra_messages"] = [UserMessage(("r1", False), ("w1", True), ("t1", False))]
        ui = FakeUI({"verbose_tools": False})
        with tempfile.TemporaryDirectory() as tmp:
            self._run_with(captured, ui, tmp)

        self.assertEqual(ui.tools, [
            ("file_write", "Write a file", "running", "w1"),
            ("file_read", "Read index.html", "running", "r1"),
            ("file_write", "Write index.html", "running", "w1"),
            ("file_read", "Read index.html", "completed", "r1"),
            ("file_write", "Write index.html", "failed", "w1"),
        ])

    def test_the_web_ui_emits_a_command_event_the_margin_notes_can_read(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
        from unittest.mock import Mock
        from web_ui_adapter import WebUI
        from web_models import EventType
        ui = WebUI("ses_x", Mock(), Mock(), Mock())
        emitted = []
        ui._emit = lambda event_type, data: emitted.append((event_type, data))
        ui.show_provider_tool("file_read", "Read a.py", "running", "toolu_1")
        self.assertEqual(emitted, [(EventType.CODEX_COMMAND, {
            "command": "Read a.py", "status": "running", "tool": "file_read",
            "label": "Read a.py", "call_id": "toolu_1",
        })])

    def test_tool_labels_read_like_native_ones(self):
        activity = provider_module._tool_activity
        self.assertEqual(activity("Bash", {"command": "ls   -la\n"}), ("shell_run", "Run: ls -la"))
        self.assertEqual(activity("Edit", {"file_path": "/a/b/c.py"}), ("file_replace", "Update c.py"))
        self.assertEqual(activity("Grep", {"pattern": "TODO"}), ("content_search", "Search TODO"))
        self.assertEqual(activity("Glob", {"pattern": "**/*.py"}), ("file_list", "List **/*.py"))
        self.assertEqual(activity("WebFetch", {"url": "https://x.dev"}), ("web_fetch", "Fetch https://x.dev"))
        self.assertEqual(activity("Read", {}), ("file_read", "Read a file"))
        self.assertEqual(activity("mcp__thing__go", {}), ("mcp__thing__go", "mcp__thing__go"))
        for skipped in ("Task", "TodoWrite", provider_module.ASK_TOOL_QUALIFIED):
            self.assertIsNone(activity(skipped, {}))

    def test_reasoning_and_answer_stream_to_their_own_surfaces(self):
        captured = {
            "stream_events": [
                {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Weigh"}},
                {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "ing it"}},
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Done"}},
                {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": "{"}},
                {"type": "message_stop"},
            ],
        }
        store = FakeStore()
        ui = FakeUI()
        meta = SimpleNamespace(
            id="ses_claude", project_id="project", task_id="task", kind="project",
            message_count=1, claude_state={},
        )
        with tempfile.TemporaryDirectory() as tmp:
            sdk = fake_sdk(captured)
            captured["blocks"] = [sdk.ThinkingBlock("Weighing it"), sdk.TextBlock("Done")]
            with (
                patch.dict(sys.modules, {"claude_agent_sdk": sdk}),
                patch.object(provider_module.utils, "UI_VERBOSE_TOOLS", False),
                patch.object(provider_module.utils, "CLAUDE_AGENT_PERMISSION_MODE", ""),
            ):
                provider = provider_module.ClaudeAgentProvider(
                    timeout_seconds=30, allowed_roots=[tmp], approval_mode="always_ask",
                )
                asyncio.run(provider.run(
                    meta=meta, user_prompt="Continue", workspace=tmp, ui=ui,
                    cancel_event=threading.Event(), store=store,
                ))

        self.assertEqual(ui.thinking_deltas, ["Weigh", "ing it"])
        self.assertEqual(ui.assistant_deltas, ["Done"])
        # Reasoning is surfaced regardless of tool verbosity, and the completed
        # block carries the full text for replay.
        self.assertEqual(ui.thinking, ["Weighing it"])
        self.assertEqual(ui.assistant, ["Done"])

    def test_the_ask_tool_is_registered_and_returns_the_user_answer(self):
        captured = {}
        store = FakeStore()
        ui = FakeUI()
        ui.answers = ["the strict parser"]

        def ask_user_question(question, options=None, allow_free_text=True):
            ui.asked.append((question, list(options or []), allow_free_text))
            return ui.answers.pop(0) if ui.answers else None

        ui.asked = []
        ui.ask_user_question = ask_user_question
        meta = SimpleNamespace(
            id="ses_claude", project_id="project", task_id="task", kind="project",
            message_count=1, claude_state={},
        )
        with tempfile.TemporaryDirectory() as tmp:
            sdk = fake_sdk(captured)
            with (
                patch.dict(sys.modules, {"claude_agent_sdk": sdk}),
                patch.object(provider_module.utils, "UI_VERBOSE_TOOLS", False),
                patch.object(provider_module.utils, "CLAUDE_AGENT_PERMISSION_MODE", ""),
            ):
                provider = provider_module.ClaudeAgentProvider(
                    timeout_seconds=30, allowed_roots=[tmp], approval_mode="always_ask",
                )
                asyncio.run(provider.run(
                    meta=meta, user_prompt="Continue", workspace=tmp, ui=ui,
                    cancel_event=threading.Event(), store=store,
                ))

            server = captured["options"]["mcp_servers"][provider_module.ASK_SERVER_NAME]
            self.assertIs(server, captured["mcp_server"])
            # Naming the tool in allowed_tools would shadow the approval
            # callback for it, so registration alone must be enough.
            self.assertNotIn("allowed_tools", captured["options"])

            handler = server["tools"][provider_module.ASK_TOOL_NAME].handler
            result = asyncio.run(handler({"question": "Which parser?", "options": ["fast", "strict"]}))

        self.assertEqual(ui.asked, [("Which parser?", ["fast", "strict"], True)])
        self.assertEqual(result["content"][0]["text"], "The user answered: the strict parser")

        unanswered = asyncio.run(handler({"question": "Which parser?"}))
        self.assertTrue(unanswered["content"][0]["text"].startswith("No answer:"))

    def test_a_subagents_messages_stay_out_of_the_answer(self):
        # The SDK forwards a Task subagent's messages and stream events tagged
        # with parent_tool_use_id; they belong to that agent, not the answer.
        captured = {}
        sdk = fake_sdk(captured)

        def tool_use(block_id, name, tool_input):
            block = sdk.ToolUseBlock()
            block.id, block.name, block.input = block_id, name, tool_input
            return block

        def child(message):
            message.parent_tool_use_id = "task_1"
            return message

        captured["blocks"] = [tool_use("task_1", "Task", {"description": "Review", "subagent_type": "reviewer"})]
        captured["extra_messages"] = [
            child(sdk.StreamEvent({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Child "}})),
            child(sdk.AssistantMessage([
                sdk.ThinkingBlock("child thinking"),
                tool_use("bash_1", "Bash", {"command": "rg -n startLive"}),
                sdk.TextBlock("Child report."),
            ])),
            sdk.AssistantMessage([sdk.TextBlock("Root answer.")]),
        ]
        ui = FakeUI()
        meta = SimpleNamespace(id="ses_claude", project_id="project", task_id="task", kind="project",
                               message_count=1, claude_state={})
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(sys.modules, {"claude_agent_sdk": sdk}), \
                patch.object(provider_module.utils, "UI_VERBOSE_TOOLS", False), \
                patch.object(provider_module.utils, "CLAUDE_AGENT_PERMISSION_MODE", ""):
            provider = provider_module.ClaudeAgentProvider(timeout_seconds=30, allowed_roots=[tmp])
            asyncio.run(provider.run(meta=meta, user_prompt="Review", workspace=tmp, ui=ui,
                                     cancel_event=threading.Event(), store=FakeStore()))

        self.assertEqual(ui.assistant, ["Root answer."])
        self.assertEqual(ui.assistant_deltas, [])
        self.assertEqual(ui.thinking, [])
        self.assertNotIn("bash_1", [call_id for *_rest, call_id in ui.tools])
        progress = [e for e in ui.agent_events if e["action"] == "tool_call"]
        self.assertEqual(len(progress), 1)
        self.assertEqual(progress[0]["agent_id"], "task_1")
        self.assertIn("rg -n startLive", progress[0]["text"])
        self.assertNotIn("status", progress[0])

    def test_the_ask_tool_is_not_offered_to_a_ui_that_cannot_ask(self):
        captured = {}
        store = FakeStore()
        meta = SimpleNamespace(
            id="ses_claude", project_id="project", task_id="task", kind="project",
            message_count=1, claude_state={},
        )
        with tempfile.TemporaryDirectory() as tmp:
            sdk = fake_sdk(captured)
            with (
                patch.dict(sys.modules, {"claude_agent_sdk": sdk}),
                patch.object(provider_module.utils, "CLAUDE_AGENT_PERMISSION_MODE", ""),
            ):
                provider = provider_module.ClaudeAgentProvider(
                    timeout_seconds=30, allowed_roots=[tmp], approval_mode="always_ask",
                )
                asyncio.run(provider.run(
                    meta=meta, user_prompt="Continue", workspace=tmp, ui=FakeUI(),
                    cancel_event=threading.Event(), store=store,
                ))

        self.assertNotIn("mcp_servers", captured["options"])

    def test_verbosity_follows_the_run_setting_over_the_global_default(self):
        with patch.object(provider_module.utils, "UI_VERBOSE_TOOLS", True):
            self.assertFalse(provider_module._verbose(FakeUI({"verbose_tools": False})))
            self.assertTrue(provider_module._verbose(FakeUI({})))
        with patch.object(provider_module.utils, "UI_VERBOSE_TOOLS", False):
            self.assertTrue(provider_module._verbose(FakeUI({"verbose_tools": True})))
            self.assertFalse(provider_module._verbose(FakeUI({})))


if __name__ == "__main__":
    unittest.main()


class IdleClockTests(unittest.IsolatedAsyncioTestCase):
    async def test_activity_restarts_the_countdown_and_user_waits_pause_it(self):
        clock = provider_module.IdleClock(0.2)
        async with asyncio.timeout(0.2) as timeout:
            clock.bind(timeout)
            for _ in range(4):  # 0.4s in total, but active every 0.1s
                await asyncio.sleep(0.1)
                clock.touch()
            with clock.waiting_for_user():  # longer than the limit
                await asyncio.sleep(0.4)
                clock.touch()  # activity while waiting does not restart a paused clock
                await asyncio.sleep(0.1)

    async def test_a_stalled_run_still_times_out(self):
        clock = provider_module.IdleClock(0.1)
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0.1) as timeout:
                clock.bind(timeout)
                await asyncio.sleep(0.5)


class BackgroundTaskWaitTests(unittest.IsolatedAsyncioTestCase):
    class Msg:
        def __init__(self, subtype="", data=None):
            self.subtype = subtype
            self.data = data or {}

    class ResultMessage:
        pass

    class Client:
        def __init__(self, messages):
            self.messages = messages
            self.read = 0

        async def receive_messages(self):
            for message in self.messages:
                self.read += 1
                if message == "hang":
                    await asyncio.sleep(3600)
                yield message

    async def collect(self, client, stop=lambda: False):
        waits = []
        seen = [m async for m in provider_module._messages_until_settled(client, stop, waits.append)]
        return seen, waits

    async def test_a_run_without_background_tasks_ends_at_its_result(self):
        result = self.ResultMessage()
        client = self.Client([self.Msg("init"), result, "hang"])
        seen, waits = await self.collect(client)
        self.assertIs(seen[-1], result)
        self.assertEqual(waits, [])

    async def test_a_background_task_is_awaited_and_its_follow_up_turn_read(self):
        first, second = self.ResultMessage(), self.ResultMessage()
        reply = self.Msg("assistant")
        client = self.Client([
            self.Msg("task_started", {"task_id": "b1", "description": "poll"}),
            first,
            self.Msg("task_notification", {"task_id": "b1", "status": "completed"}),
            reply,
            second,
            "hang",
        ])
        seen, waits = await self.collect(client)
        self.assertIn(reply, seen)
        self.assertIs(seen[-1], second)
        self.assertEqual(waits, [1])

    async def test_a_task_ended_by_task_updated_counts_as_done(self):
        second = self.ResultMessage()
        client = self.Client([
            self.Msg("task_started", {"task_id": "b1"}),
            self.ResultMessage(),
            self.Msg("task_updated", {"task_id": "b1", "patch": {"status": "killed"}}),
            second,
            "hang",
        ])
        seen, _ = await self.collect(client)
        self.assertIs(seen[-1], second)

    async def test_a_cancelled_run_does_not_wait(self):
        result = self.ResultMessage()
        client = self.Client([self.Msg("task_started", {"task_id": "b1"}), result, "hang"])
        seen, _ = await self.collect(client, stop=lambda: True)
        self.assertIs(seen[-1], result)

    async def test_no_follow_up_turn_ends_after_the_grace_period(self):
        client = self.Client([
            self.Msg("task_started", {"task_id": "b1"}),
            self.ResultMessage(),
            self.Msg("task_notification", {"task_id": "b1", "status": "stopped"}),
            "hang",
        ])
        with patch.object(provider_module, "_FOLLOW_UP_GRACE_SECONDS", 0.05):
            seen, _ = await self.collect(client)
        self.assertEqual(seen[-1].subtype, "task_notification")
