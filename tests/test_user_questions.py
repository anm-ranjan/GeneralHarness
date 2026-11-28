import asyncio
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
AGENT = BACKEND / "agent"
for path in (BACKEND, AGENT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import codex_app_server_provider as codex_provider
import claude_agent_provider as claude_provider
import harness_agent as agent
import web_app
from web_models import EventType
from web_session import ActiveRun, SessionManager
from web_ui_adapter import WebUI

run_routes = web_app.web_routes.runs


class ActiveRunQuestionTests(unittest.TestCase):
    def test_an_answer_releases_the_waiting_run(self):
        run = ActiveRun("ses_1")
        answered = []

        def responder():
            while run.pending_question_id is None:
                pass
            answered.append(run.answer_question(run.pending_question_id, "use the parser"))

        thread = threading.Thread(target=responder)
        thread.start()
        result = run.ask_question("qst_1", timeout=5)
        thread.join()

        self.assertEqual(result, "use the parser")
        self.assertEqual(answered, [True])
        self.assertIsNone(run.pending_question_id)

    def test_an_immediate_answer_after_registration_is_not_lost(self):
        run = ActiveRun("ses_1")
        self.assertTrue(run.begin_question("qst_1"))
        self.assertTrue(run.answer_question("qst_1", "fast"))
        self.assertEqual(run.wait_for_question("qst_1", timeout=0), "fast")

    def test_an_unanswered_question_times_out_as_no_answer(self):
        run = ActiveRun("ses_1")
        self.assertIsNone(run.ask_question("qst_1", timeout=0.05))
        self.assertIsNone(run.pending_question_id)

    def test_a_stale_question_id_is_rejected(self):
        run = ActiveRun("ses_1")
        self.assertFalse(run.answer_question("qst_gone", "hi"))

    def test_cancellation_releases_the_question_as_unanswered(self):
        run = ActiveRun("ses_1")
        self.assertTrue(run.begin_question("qst_1"))
        self.assertTrue(run.cancel_question("qst_1"))
        self.assertIsNone(run.wait_for_question("qst_1", timeout=0))
        self.assertIsNone(run.pending_question_id)

    def test_sessions_awaiting_an_answer_are_listed(self):
        manager = SessionManager()
        run = manager.start_run("ses_a")
        manager.start_run("ses_b")
        self.assertEqual(manager.pending_question_session_ids(), [])

        run.begin_question("qst_1")
        self.assertEqual(manager.pending_question_session_ids(), ["ses_a"])


class FakeAskUI:
    def __init__(self, answers=None):
        self.asked = []
        self.answers = list(answers or [])

    def ask_user_question(self, question, options=None, allow_free_text=True):
        self.asked.append((question, list(options or []), allow_free_text))
        return self.answers.pop(0) if self.answers else None


class NativeAskToolTests(unittest.TestCase):
    def test_the_answer_is_handed_back_to_the_model(self):
        ui = FakeAskUI(["the second one"])
        result = agent._ask_user({"question": "Which parser?", "options": ["a", "b"]}, ui)

        self.assertEqual(ui.asked, [("Which parser?", ["a", "b"], True)])
        self.assertEqual(result, "The user answered: the second one")

    def test_no_answer_tells_the_model_to_proceed_rather_than_guess_silently(self):
        for answer in (None, "", "   "):
            with self.subTest(answer=answer):
                result = agent._ask_user({"question": "Which parser?"}, FakeAskUI([answer]))
                self.assertTrue(result.startswith("No answer:"))
                self.assertIn("best judgement", result)

    def test_a_ui_without_a_question_surface_does_not_stall_the_run(self):
        result = agent._ask_user({"question": "Which parser?"}, SimpleNamespace())
        self.assertTrue(result.startswith("No answer:"))

    def test_a_missing_question_is_a_tool_error(self):
        self.assertTrue(agent._ask_user({}, FakeAskUI()).startswith("ERROR"))
        self.assertTrue(
            agent._ask_user({"question": "q", "options": "not a list"}, FakeAskUI()).startswith("ERROR")
        )

    def test_text_before_a_question_is_shown_and_other_commentary_is_not(self):
        for tool, content, shown in (
            ("ask_user", "  I found two parsers.\n", ["I found two parsers.", "done"]),
            ("ask_user", "", ["done"]),
            ("list_dir", "Looking around first.", ["done"]),
        ):
            with self.subTest(tool=tool, content=content):
                call = {"role": "assistant", "content": content, "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": tool, "arguments": '{"question": "Which parser?"}'},
                }]}
                responses = iter([
                    {"choices": [{"message": call, "finish_reason": "tool_calls"}]},
                    {"choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]},
                ])
                ui = Mock(run_settings={"verbose_tools": False})
                with patch.object(agent, "log_interaction"), \
                        patch.object(agent, "execute_tool", return_value="The user answered: first"):
                    agent.run_agent("parse it", [{"role": "system", "content": "rules"}], max_iterations=3,
                                    ui=ui, api_caller=lambda *a, **kw: next(responses))
                self.assertEqual([c.args[0] for c in ui.show_assistant_markdown.call_args_list], shown)

    def test_the_tool_is_offered_to_the_model(self):
        names = {t["function"]["name"] for t in agent.TOOLS}
        self.assertIn("ask_user", names)
        # Asking is not a filesystem write, so it must not require approval.
        self.assertNotIn("ask_user", agent.WRITE_TOOL_NAMES)


class FakeTransport:
    def __init__(self):
        self.responses = []

    async def respond(self, request_id, result):
        self.responses.append((request_id, result))

    async def respond_error(self, request_id, code, message):
        self.responses.append((request_id, {"error": code, "message": message}))


class CodexQuestionTests(unittest.IsolatedAsyncioTestCase):
    def _provider(self):
        provider = codex_provider.CodexAppServerProvider(timeout_seconds=2, allowed_roots=[])
        transport = FakeTransport()
        provider.transport = transport
        return provider, transport

    async def test_questions_are_answered_one_at_a_time_and_keyed_by_id(self):
        provider, transport = self._provider()
        ui = FakeAskUI(["ripgrep", "yes"])
        msg = {
            "id": 7,
            "method": "item/tool/requestUserInput",
            "params": {
                "questions": [
                    {"id": "q1", "question": "Which search tool?", "options": [{"label": "ripgrep"}, "grep"]},
                    {"id": "q2", "header": "Confirm", "question": "Include tests?"},
                ]
            },
        }

        await provider._handle_server_request(msg, ui)

        self.assertEqual(
            ui.asked,
            [("Which search tool?", ["ripgrep", "grep"], True), ("Include tests?", [], True)],
        )
        self.assertEqual(
            transport.responses,
            [(7, {"answers": {"q1": {"answers": ["ripgrep"]}, "q2": {"answers": ["yes"]}}})],
        )

    async def test_unanswered_questions_are_simply_absent(self):
        provider, transport = self._provider()
        ui = FakeAskUI([None])
        msg = {
            "id": 8,
            "method": "item/tool/requestUserInput",
            "params": {"questions": [{"id": "q1", "question": "Which search tool?"}]},
        }

        await provider._handle_server_request(msg, ui)

        self.assertEqual(transport.responses, [(8, {"answers": {}})])

    async def test_a_ui_without_a_question_surface_still_answers_the_protocol(self):
        provider, transport = self._provider()
        msg = {
            "id": 9,
            "method": "item/tool/requestUserInput",
            "params": {"questions": [{"id": "q1", "question": "Which search tool?"}]},
        }

        await provider._handle_server_request(msg, SimpleNamespace())

        self.assertEqual(transport.responses, [(9, {"answers": {}})])

    async def test_an_elicitation_is_declined_only_when_it_goes_unanswered(self):
        provider, transport = self._provider()
        await provider._handle_server_request(
            {"id": 10, "method": "mcpServer/elicitation/request", "params": {"message": "Which branch?"}},
            FakeAskUI(["main"]),
        )
        self.assertEqual(transport.responses, [(10, {"action": "accept", "content": {"answer": "main"}})])

        provider, transport = self._provider()
        await provider._handle_server_request(
            {"id": 11, "method": "mcpServer/elicitation/request", "params": {"message": "Which branch?"}},
            FakeAskUI([None]),
        )
        self.assertEqual(transport.responses, [(11, {"action": "decline", "content": None})])

    async def test_a_permission_prompt_is_declined_unless_explicitly_allowed(self):
        prompt = 'Allow Computer Use to use "Google Chrome"?'
        for answer, action in [("No", "decline"), ("No you can plot it here", "decline"), ("Allow", "accept")]:
            provider, transport = self._provider()
            await provider._handle_server_request(
                {"id": 12, "method": "mcpServer/elicitation/request", "params": {"message": prompt}},
                FakeAskUI([answer]),
            )
            self.assertEqual(transport.responses[0][1]["action"], action, answer)


class CodexElicitationSchemaTests(unittest.IsolatedAsyncioTestCase):
    def _provider(self):
        provider = codex_provider.CodexAppServerProvider(timeout_seconds=2, allowed_roots=[])
        transport = FakeTransport()
        provider.transport = transport
        return provider, transport

    async def _answer(self, params, answers):
        provider, transport = self._provider()
        ui = FakeAskUI(answers)
        await provider._handle_server_request({"id": 20, "method": "mcpServer/elicitation/request", "params": params}, ui)
        return ui, transport.responses[0][1]

    def test_the_question_tool_is_enabled_in_default_mode(self):
        provider = codex_provider.CodexAppServerProvider(timeout_seconds=2, allowed_roots=[])
        self.assertIn("features.default_mode_request_user_input=true", provider.transport.config_overrides)

    async def test_form_fields_are_answered_in_their_schema_types(self):
        schema = {"type": "object", "required": ["branch", "count"], "properties": {
            "branch": {"type": "string", "title": "Branch", "enum": ["main", "dev"]},
            "count": {"type": "integer", "title": "How many"},
            "force": {"type": "boolean", "title": "Force"},
            "labels": {"type": "array", "items": {"anyOf": [{"const": "bug", "title": "Bug"}, {"const": "ui", "title": "UI"}]}},
        }}
        ui, reply = await self._answer({"mode": "form", "message": "Configure", "requestedSchema": schema},
                                       ["dev", "3", "No", "Bug, UI"])
        self.assertEqual(reply, {"action": "accept", "content": {"branch": "dev", "count": 3, "force": False, "labels": ["bug", "ui"]}})
        self.assertEqual(ui.asked[0][1], ["main", "dev"])
        self.assertEqual(ui.asked[2][1], ["Yes", "No"])

    async def test_a_missing_or_invalid_required_field_declines(self):
        schema = {"type": "object", "required": ["count"], "properties": {"count": {"type": "integer"}}}
        _ui, reply = await self._answer({"mode": "form", "message": "How many?", "requestedSchema": schema}, ["lots"])
        self.assertEqual(reply, {"action": "decline", "content": None})

    async def test_a_schema_without_fields_is_a_confirmation(self):
        params = {"mode": "form", "message": "Allow the tool to run?", "requestedSchema": {"type": "object", "properties": {}}}
        ui, reply = await self._answer(params, ["Allow"])
        self.assertEqual(reply, {"action": "accept", "content": {}})
        self.assertEqual(ui.asked[0][1], ["Allow", "Deny"])
        _ui, reply = await self._answer(params, ["Deny"])
        self.assertEqual(reply["action"], "decline")

    async def test_url_mode_shows_the_link(self):
        params = {"mode": "url", "message": "Sign in to continue", "url": "https://example.com/auth", "elicitationId": "e1"}
        ui, reply = await self._answer(params, ["Done"])
        self.assertIn("https://example.com/auth", ui.asked[0][0])
        self.assertEqual(reply, {"action": "accept", "content": None})


class ClaudeBuiltinQuestionTests(unittest.IsolatedAsyncioTestCase):
    async def test_answers_are_returned_in_updated_input(self):
        tool_input = {"questions": [
            {"question": "Which colour?", "header": "Colour", "multiSelect": False,
             "options": [{"label": "Red", "description": "warm"}, {"label": "Blue", "description": "cool"}]},
        ]}
        ui = FakeAskUI(["Blue"])
        answered = await claude_provider.answer_builtin_questions(tool_input, ui)
        self.assertEqual(ui.asked, [("Which colour?", ["Red", "Blue"], True)])
        self.assertEqual(answered["answers"], {"Which colour?": "Blue"})
        self.assertEqual(answered["questions"], tool_input["questions"])

    async def test_no_answer_or_no_question_surface_returns_none(self):
        tool_input = {"questions": [{"question": "Which colour?", "options": []}]}
        self.assertIsNone(await claude_provider.answer_builtin_questions(tool_input, FakeAskUI([None])))
        self.assertIsNone(await claude_provider.answer_builtin_questions(tool_input, object()))

    def test_it_is_not_shown_as_a_tool_on_the_live_line(self):
        self.assertIsNone(claude_provider._tool_activity("AskUserQuestion", {}))


class QuestionToolRuleTests(unittest.TestCase):
    def test_every_provider_is_told_to_ask_through_its_question_tool(self):
        meta = SimpleNamespace(kind="project", id="s", project_id="p", task_id="t")
        chat = SimpleNamespace(kind="chat", id="s", project_id="p", task_id="t")
        prompts = {
            "native": (agent._clarification_fragment(), "ask_user"),
            "codex": (codex_provider.build_developer_instructions(), "request_user_input"),
            "claude": (claude_provider.build_system_prompt_append(meta), "AskUserQuestion"),
            "claude chat": (claude_provider.build_system_prompt_append(chat), "AskUserQuestion"),
        }
        for name, (prompt, tool) in prompts.items():
            self.assertIn("QUESTIONS:", prompt, name)
            self.assertIn(tool, prompt, name)
            self.assertIn("says what to ask, not how", prompt, name)


class RecordingManager:
    def __init__(self):
        self.events = []
        self.run_states = []

    def emit_event(self, event):
        self.events.append(event)

    def notify_run_state(self, session_id, state):
        self.run_states.append(state)

    def get_active_run(self, _session_id):
        return None


class RecordingStore:
    def append_event(self, event):
        pass


class ScriptedRun:
    def __init__(self, answer):
        self.answer = answer
        self.asked = []

    def begin_question(self, question_id):
        self.asked.append(question_id)
        return True

    def wait_for_question(self, question_id):
        return self.answer

    def clear_question(self, question_id):
        return True


class WebQuestionRoundTripTests(unittest.TestCase):
    def _ask(self, answer, **kwargs):
        manager = RecordingManager()
        run = ScriptedRun(answer)
        ui = WebUI("ses_1", manager, run, RecordingStore())
        result = ui.ask_user_question("Which parser?", **kwargs)
        return result, manager, run

    def test_the_run_is_marked_waiting_while_the_question_is_open(self):
        result, manager, run = self._ask("the second one", options=["first", "second"])

        self.assertEqual(result, "the second one")
        self.assertEqual(manager.run_states, ["waiting_input", "running"])

        required, resolved = manager.events
        self.assertEqual(required.type, EventType.QUESTION_REQUIRED)
        self.assertEqual(required.data["question"], "Which parser?")
        self.assertEqual(required.data["options"], ["first", "second"])
        self.assertEqual(required.data["question_id"], run.asked[0])
        self.assertEqual(resolved.type, EventType.QUESTION_RESOLVED)
        self.assertEqual(resolved.data, {
            "question_id": run.asked[0], "answer": "the second one", "answered": True,
        })

    def test_an_unanswered_question_resolves_as_unanswered(self):
        result, manager, _run = self._ask(None)

        self.assertIsNone(result)
        self.assertEqual(manager.run_states, ["waiting_input", "running"])
        self.assertFalse(manager.events[1].data["answered"])

    def test_free_text_stays_available_when_no_options_are_offered(self):
        _result, manager, _run = self._ask("x", options=[], allow_free_text=False)
        self.assertTrue(manager.events[0].data["allow_free_text"])

    def test_the_question_is_registered_before_it_is_published(self):
        run = ActiveRun("ses_1")

        class ImmediateAnswerStore:
            def append_event(self, event):
                if event.type == EventType.QUESTION_REQUIRED:
                    self.accepted = run.answer_question(event.data["question_id"], "immediate")

        store = ImmediateAnswerStore()
        manager = RecordingManager()
        ui = WebUI("ses_1", manager, run, store)

        self.assertEqual(ui.ask_user_question("Which parser?"), "immediate")
        self.assertTrue(store.accepted)

    def test_publication_failure_cleans_up_the_registered_question(self):
        run = ActiveRun("ses_1")

        class FailingStore:
            def append_event(self, _event):
                raise OSError("disk unavailable")

        ui = WebUI("ses_1", RecordingManager(), run, FailingStore())
        with self.assertRaisesRegex(OSError, "disk unavailable"):
            ui.ask_user_question("Which parser?")
        self.assertIsNone(run.pending_question_id)

    def test_cancelled_question_emits_an_unanswered_resolution(self):
        run = ActiveRun("ses_1")
        manager = RecordingManager()
        ui = WebUI("ses_1", manager, run, RecordingStore())
        result = []
        worker = threading.Thread(target=lambda: result.append(ui.ask_user_question("Continue?")))
        worker.start()
        while run.pending_question_id is None:
            pass
        run.cancel_question(run.pending_question_id)
        worker.join(timeout=2)

        self.assertEqual(result, [None])
        self.assertEqual(manager.events[-1].type, EventType.QUESTION_RESOLVED)
        self.assertEqual(manager.events[-1].data["answered"], False)
        self.assertIsNone(manager.events[-1].data["answer"])


class QuestionRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_blank_answers_are_rejected_without_resolving_the_question(self):
        run = ActiveRun("ses_1")
        run.begin_question("qst_1")
        with patch.object(run_routes.web_app._manager, "get_active_run", return_value=run):
            with self.assertRaises(HTTPException) as ctx:
                await run_routes.answer_question(
                    "ses_1", SimpleNamespace(question_id="qst_1", answer="   ")
                )
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(run.pending_question_id, "qst_1")

    async def test_stale_ids_are_rejected(self):
        run = ActiveRun("ses_1")
        run.begin_question("qst_live")
        with patch.object(run_routes.web_app._manager, "get_active_run", return_value=run):
            with self.assertRaises(HTTPException) as ctx:
                await run_routes.answer_question(
                    "ses_1", SimpleNamespace(question_id="qst_stale", answer="yes")
                )
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_cancel_route_releases_a_question_without_an_answer(self):
        run = ActiveRun("ses_1")
        run.begin_question("qst_1")
        with patch.object(run_routes.web_app._manager, "get_active_run", return_value=run):
            self.assertEqual(await run_routes.cancel_run("ses_1"), {"status": "cancelling"})
        self.assertIsNone(run.wait_for_question("qst_1", timeout=0))


if __name__ == "__main__":
    unittest.main()
