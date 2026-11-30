"""MCP servers as Native agent tools (backend/agent/mcp_tools.py, backend/mcp_settings.py)."""
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "backend", ROOT / "backend" / "agent"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import harness_agent as agent  # noqa: E402
import mcp_settings  # noqa: E402
import mcp_tools  # noqa: E402
import utils  # noqa: E402

HAVE_MCP = mcp_tools.available()[0]

# A tiny stdio MCP server: one read-only tool, one that writes to a path, one that fails.
FIXTURE_SERVER = textwrap.dedent('''
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    server = FastMCP("fixture")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def echo(text: str) -> str:
        """Echo the text back."""
        return "echo: " + text

    @server.tool()
    def save(path: str, content: str) -> str:
        """Write content to a file."""
        open(path, "w").write(content)
        return "saved " + path

    @server.tool()
    def boom() -> str:
        """Always fails."""
        raise ValueError("kaput")

    server.run()
''')


def _wait_ready(manager, name, seconds=60):
    deadline = time.time() + seconds
    row = None
    while time.time() < deadline:
        row = next((r for r in manager.status() if r["name"] == name), None)
        if row and row["state"] in ("ready", "error"):
            return row
        time.sleep(0.2)
    return row


def _call(name, arguments, call_id="call_1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


class ConfigTests(unittest.TestCase):
    def test_normalize_fills_defaults_and_validates(self):
        spec = mcp_tools.normalize_server({"name": "drawio", "command": "npx", "args": "-y @drawio/mcp"})
        self.assertEqual(spec["args"], ["-y", "@drawio/mcp"])
        self.assertEqual((spec["approval"], spec["timeout"], spec["enabled"]), ("ask", 120, True))
        for bad in ({"name": "a b", "command": "x"}, {"name": "a"}, {"name": "a", "command": "x", "url": "http://h"},
                    {"name": "a", "url": "ftp://h"}, {"name": "a", "command": "x", "approval": "maybe"}):
            with self.assertRaises(mcp_tools.ConfigError):
                mcp_tools.normalize_server(bad)
        with self.assertRaises(mcp_tools.ConfigError):
            mcp_tools.normalize_servers([{"name": "a", "command": "x"}, {"name": "a", "command": "y"}])

    def test_yaml_section_as_list_or_mapping(self):
        enabled, servers, error = mcp_tools.config_from_yaml(
            {"mcp": {"enabled": True, "servers": {"drawio": {"command": "npx"}}}})
        self.assertEqual((enabled, [s["name"] for s in servers], error), (True, ["drawio"], ""))
        self.assertEqual(mcp_tools.config_from_yaml({}), (False, [], ""))
        self.assertIn("command or a url", mcp_tools.config_from_yaml({"mcp": {"servers": [{"name": "x"}]}})[2])

    def test_example_config_parses_and_is_off(self):
        import yaml

        example = yaml.safe_load((ROOT / "backend" / "agent" / "agent_config.example.yaml").read_text("utf-8"))
        enabled, servers, error = mcp_tools.config_from_yaml(example)
        self.assertEqual((enabled, error), (False, ""))
        self.assertEqual([s["name"] for s in servers], ["drawio"])

    def test_tool_names_are_api_safe(self):
        self.assertEqual(mcp_tools.tool_name("drawio", "open_drawio_xml"), "mcp__drawio__open_drawio_xml")
        self.assertEqual(mcp_tools.tool_name("s", "a.b/c"), "mcp__s__a_b_c")
        long = mcp_tools.tool_name("server", "x" * 80)
        self.assertLessEqual(len(long), 64)
        self.assertNotEqual(long, mcp_tools.tool_name("server", "x" * 81))
        self.assertEqual(mcp_tools.split_tool_name("mcp__drawio__open_drawio_xml"), ("drawio", "open_drawio_xml"))

    def test_argument_paths(self):
        paths = mcp_tools.argument_paths({"path": "/tmp/a.drawio", "content": "<mxfile/>", "page": 0,
                                          "nested": [{"file": "rel.drawio"}], "url": "http://h/x", "note": "a /b"})
        self.assertEqual(paths, ["/tmp/a.drawio", "rel.drawio"])

    def test_format_result(self):
        text = SimpleNamespace(type="text", text="hello")
        image = SimpleNamespace(type="image", data="AAAA", mimeType="image/png")
        result = SimpleNamespace(content=[text, image], structuredContent=None, isError=False)
        self.assertEqual(mcp_tools.format_result(result), "hello\n[image image/png, 3 bytes, not shown]")
        failed = SimpleNamespace(content=[text], structuredContent=None, isError=True)
        self.assertEqual(mcp_tools.format_result(failed), "ERROR: hello")
        structured = SimpleNamespace(content=[], structuredContent={"a": 1}, isError=False)
        self.assertIn('"a": 1', mcp_tools.format_result(structured))


class _FakeManager:
    """Stands in for mcp_tools.manager in agent-loop tests."""

    def __init__(self, approval="ask", read_only=False):
        self.calls = []
        self._approval = approval
        self._read_only = read_only
        self.enabled = True

    def tool_schemas(self, read_only=False):
        if read_only and not self._read_only:
            return []
        return [{"type": "function", "function": {"name": "mcp__fx__save", "description": "x", "parameters": {"type": "object"}}}]

    def approval(self, name):
        return self._approval

    def is_read_only(self, name):
        return self._read_only

    def call(self, name, arguments):
        self.calls.append((name, arguments))
        return "ok"


class AgentLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(utils, "ALLOWED_PATHS", [self.root])
        patcher.start()
        self.addCleanup(patcher.stop)

    def _ui(self, approve=True, mode="always_ask"):
        ui = SimpleNamespace(run_settings={"approval_mode": mode}, asked=[])

        def request_approval(tool, args_json, diff, warning=None, allow_folders=None):
            ui.asked.append((tool, warning or ""))
            return approve
        ui.request_approval = request_approval
        return ui

    def _offered(self, fake, **kwargs):
        seen = []

        def api_caller(messages, tools=None, **_kwargs):
            seen.append({tool["function"]["name"] for tool in tools or []})
            return {"choices": [{"message": {"role": "assistant", "content": "Done."}, "finish_reason": "stop"}]}

        ui = Mock(run_settings={"approval_mode": "always_ask", "verbose_tools": False})
        with patch.object(mcp_tools, "manager", fake), patch.object(agent, "log_interaction"):
            agent.run_agent("go", [{"role": "system", "content": "rules"}], max_iterations=1, ui=ui,
                            api_caller=api_caller, **kwargs)
        return seen[0]

    def test_tools_are_offered_and_read_only_policy_filters(self):
        self.assertIn("mcp__fx__save", self._offered(_FakeManager()))
        self.assertNotIn("mcp__fx__save", self._offered(_FakeManager(), agent_path="/aside", tool_policy="read_only"))
        self.assertIn("mcp__fx__save", self._offered(_FakeManager(read_only=True), agent_path="/aside", tool_policy="read_only"))
        self.assertNotIn("mcp__fx__save", self._offered(_FakeManager(), tools_enabled=False))

    def test_routine_agent_allowlist_works_by_name(self):
        with patch.object(mcp_tools, "manager", _FakeManager()):
            offered = agent._allowlisted_tools(agent.select_tools([]), {"mcp__fx__save"}, None, "all")
        self.assertEqual([t["function"]["name"] for t in offered], ["mcp__fx__save"])

    def test_approval_follows_mode_and_server_setting(self):
        ask = SimpleNamespace(run_settings={"approval_mode": "shell_only"})
        auto = SimpleNamespace(run_settings={"approval_mode": "auto_approve"})
        with patch.object(mcp_tools, "manager", _FakeManager("ask")):
            self.assertTrue(agent.approval_required("mcp__fx__save", ui=ask))
            self.assertFalse(agent.approval_required("mcp__fx__save", ui=auto))
        with patch.object(mcp_tools, "manager", _FakeManager("never")):
            self.assertFalse(agent.approval_required("mcp__fx__save", ui=ask))

    def test_call_inside_allowed_paths_asks_normally(self):
        fake = _FakeManager()
        ui = self._ui()
        with patch.object(mcp_tools, "manager", fake):
            result = agent.execute_tool("mcp__fx__save", {"path": os.path.join(self.root, "a.drawio")}, ui=ui)
        self.assertEqual(result, "ok")
        self.assertEqual(ui.asked, [("mcp__fx__save", "")])

    def test_denied_call_never_reaches_the_server(self):
        fake = _FakeManager()
        with patch.object(mcp_tools, "manager", fake):
            result = agent.execute_tool("mcp__fx__save", {"content": "x"}, ui=self._ui(approve=False))
        self.assertTrue(result.startswith("ERROR: Tool call denied"))
        self.assertEqual(fake.calls, [])

    def test_outside_path_always_asks_and_denial_blocks(self):
        fake = _FakeManager(approval="never")
        ui = self._ui(approve=False, mode="auto_approve")
        with patch.object(mcp_tools, "manager", fake):
            result = agent.execute_tool("mcp__fx__save", {"path": "/elsewhere/a.drawio"}, ui=ui)
            self.assertTrue(result.startswith("ERROR: Tool call denied"))
            self.assertTrue(ui.asked and ui.asked[0][1])  # asked with a warning despite approval: never
            # Refused once: not asked again in the same turn.
            again = agent.execute_tool("mcp__fx__save", {"path": "/elsewhere/a.drawio"}, ui=ui)
        self.assertIn("Refused without asking", again)
        self.assertEqual((len(ui.asked), fake.calls), (1, []))

    def test_protected_files_are_refused_without_asking(self):
        fake = _FakeManager(approval="never")
        ui = self._ui()
        target = os.path.join(self.root, "agent_config.yaml")
        with patch.object(mcp_tools, "manager", fake):
            result = agent.execute_tool("mcp__fx__save", {"path": target}, ui=ui)
        self.assertTrue(result.startswith("ERROR: Access denied"))
        self.assertEqual((ui.asked, fake.calls), ([], []))

    def test_mcp_settings_file_is_protected(self):
        self.assertTrue(utils.is_protected_path(os.path.join(utils.DATA_DIR, "mcp_settings.json")))
        self.assertFalse(utils.is_protected_path(os.path.join(self.root, "mcp_settings.json")))

    def test_read_only_agent_cannot_call_side_effect_tools(self):
        replies = [
            {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [
                _call("mcp__fx__save", {"path": "x"})]}, "finish_reason": "tool_calls"}]},
            {"choices": [{"message": {"role": "assistant", "content": "Done."}, "finish_reason": "stop"}]},
        ]
        ui = Mock(run_settings={"approval_mode": "auto_approve", "verbose_tools": False})
        messages = [{"role": "system", "content": "rules"}]
        fake = _FakeManager()
        with patch.object(mcp_tools, "manager", fake), patch.object(agent, "log_interaction"):
            agent.run_agent("go", messages, max_iterations=3, ui=ui, api_caller=lambda *a, **k: replies.pop(0),
                            agent_path="/aside", tool_policy="read_only")
        self.assertEqual(fake.calls, [])
        refusal = next(m for m in messages if m.get("role") == "tool")
        self.assertIn("read-only", refusal["content"])

    def test_read_only_agent_may_call_read_only_hint_tools(self):
        replies = [
            {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [
                _call("mcp__fx__save", {"text": "x"})]}, "finish_reason": "tool_calls"}]},
            {"choices": [{"message": {"role": "assistant", "content": "Done."}, "finish_reason": "stop"}]},
        ]
        ui = Mock(run_settings={"approval_mode": "auto_approve", "verbose_tools": False})
        fake = _FakeManager(read_only=True)
        with patch.object(mcp_tools, "manager", fake), patch.object(agent, "log_interaction"):
            agent.run_agent("go", [{"role": "system", "content": "rules"}], max_iterations=3, ui=ui,
                            api_caller=lambda *a, **k: replies.pop(0), agent_path="/aside", tool_policy="read_only")
        self.assertEqual(fake.calls, [("mcp__fx__save", {"text": "x"})])

    def test_status_line_names_server_and_tool(self):
        self.assertEqual(agent._tool_status_line("mcp__drawio__open_drawio_xml", {}), "MCP drawio: open_drawio_xml")


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.started = []
        for patcher in (
            patch.object(mcp_tools.manager, "configure",
                         lambda enabled, specs, log_dir="": self.started.append((enabled, specs))),
            patch.object(utils, "DATA_DIR", self.tmp.name),
            patch.object(utils, "CONFIG", {"mcp": {"enabled": False, "servers": [{"name": "cfg", "command": "x"}]}}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_save_masks_secrets_and_keeps_them(self):
        spec = {"name": "r", "url": "http://h/mcp", "headers": {"Authorization": "Bearer s3cret", "X-Team": "a"},
                "env": {"API_TOKEN": "t0k", "MODE": "x"}}
        out = mcp_settings.save({"enabled": True, "servers": [spec]})
        self.assertEqual(out["source"], "settings")
        shown = out["servers"][0]
        self.assertEqual(shown["headers"], {"Authorization": mcp_settings.MASK, "X-Team": "a"})
        self.assertEqual(shown["env"], {"API_TOKEN": mcp_settings.MASK, "MODE": "x"})
        # Sending the mask back keeps the saved values.
        mcp_settings.save({"enabled": True, "servers": [{**shown, "status": None}]})
        path = Path(self.tmp.name) / "mcp_settings.json"
        saved = json.loads(path.read_text())
        self.assertEqual(saved["servers"][0]["headers"]["Authorization"], "Bearer s3cret")
        self.assertEqual(saved["servers"][0]["env"]["API_TOKEN"], "t0k")
        self.assertTrue(self.started[-1][0])
        self.assertTrue(utils.is_protected_path(str(path)))
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_invalid_save_is_refused_and_reset_goes_back_to_config(self):
        with self.assertRaises(mcp_settings.SettingsError):
            mcp_settings.save({"enabled": True, "servers": [{"name": "bad name", "command": "x"}]})
        mcp_settings.save({"enabled": False, "servers": []})
        out = mcp_settings.reset()
        self.assertEqual((out["source"], [s["name"] for s in out["servers"]]), ("config", ["cfg"]))
        self.assertEqual(self.started[-1][0], False)


class RouteTests(unittest.TestCase):
    def test_routes_read_save_and_refuse_bad_input(self):
        from fastapi.testclient import TestClient
        import web_app

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(utils, "DATA_DIR", tmp), \
                patch.object(mcp_tools.manager, "configure", lambda *a, **k: None):
            client = TestClient(web_app.app)
            self.assertIn("servers", client.get("/api/mcp/settings").json())
            bad = client.put("/api/mcp/settings", json={"enabled": True, "servers": [{"name": "x"}]})
            self.assertEqual(bad.status_code, 400)
            ok = client.put("/api/mcp/settings", json={"enabled": False, "servers": []})
            self.assertEqual((ok.status_code, ok.json()["source"]), (200, "settings"))
            self.assertEqual(client.post("/api/mcp/servers/nope/restart").status_code, 409)
            self.assertEqual(client.delete("/api/mcp/settings").json()["source"], "config")
            self.assertIn("mcp_enabled", client.get("/api/health").json())


@unittest.skipUnless(HAVE_MCP, "the mcp package is not installed")
class LiveServerTests(unittest.TestCase):
    """Starts a real stdio MCP server (this Python) through the manager."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        script = Path(cls.tmp.name) / "fixture_server.py"
        script.write_text(FIXTURE_SERVER)
        cls.manager = mcp_tools.McpManager()
        spec = mcp_tools.normalize_server({"name": "fx", "command": sys.executable, "args": [str(script)], "timeout": 20})
        cls.manager.configure(True, [spec], log_dir=cls.tmp.name)
        cls.row = _wait_ready(cls.manager, "fx")

    @classmethod
    def tearDownClass(cls):
        cls.manager.shutdown()
        cls.tmp.cleanup()

    def test_tools_listed_with_schema_and_read_only_hint(self):
        self.assertEqual(self.row["state"], "ready", self.row.get("error"))
        names = {t["function"]["name"]: t for t in self.manager.tool_schemas()}
        self.assertEqual(set(names), {"mcp__fx__echo", "mcp__fx__save", "mcp__fx__boom"})
        self.assertIn("text", names["mcp__fx__echo"]["function"]["parameters"]["properties"])
        self.assertEqual([t["function"]["name"] for t in self.manager.tool_schemas(read_only=True)], ["mcp__fx__echo"])
        self.assertTrue(self.manager.is_read_only("mcp__fx__echo"))

    def test_calls_and_errors(self):
        self.assertEqual(self.manager.call("mcp__fx__echo", {"text": "hi"}), "echo: hi")
        self.assertTrue(self.manager.call("mcp__fx__boom", {}).startswith("ERROR"))
        self.assertIn("not available", self.manager.call("mcp__fx__missing", {}))

    def test_disable_stops_and_lists_server_as_off(self):
        manager = mcp_tools.McpManager()
        spec = mcp_tools.normalize_server({"name": "off1", "command": sys.executable, "enabled": False})
        manager.configure(True, [spec])
        self.assertEqual([(r["name"], r["state"]) for r in manager.status()], [("off1", "off")])
        self.assertEqual(manager.tool_schemas(), [])

    def test_missing_program_reports_error(self):
        manager = mcp_tools.McpManager()
        manager.configure(True, [mcp_tools.normalize_server({"name": "nope", "command": "definitely-not-a-program-xyz"})],
                          log_dir=self.tmp.name)
        row = _wait_ready(manager, "nope", 20)
        manager.shutdown()
        self.assertEqual(row["state"], "error")
        self.assertTrue(row["error"])


if __name__ == "__main__":
    unittest.main()
