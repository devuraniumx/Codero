"""Core tests — run with:  python3 -m unittest discover -s tests -v"""
import json
import os
import tempfile
import unittest
from pathlib import Path

from codero import __version__
from codero.agent import Agent
from codero.banner import get_banner
from codero.config import deep_merge, load_config
from codero.providers import MockProvider, create_provider
from codero.session import load_session, save_session
from codero.themes import BUILTIN_THEMES, Theme, load_theme
from codero.tools import ToolContext, execute_tool
from codero.utils import safe_join, wrap_text


class TestUtils(unittest.TestCase):
    def test_safe_join_blocks_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(safe_join(root, "a/b.txt"), (root / "a/b.txt").resolve())
            with self.assertRaises(ValueError):
                safe_join(root, "../escape.txt")
            with self.assertRaises(ValueError):
                safe_join(root, "/etc/passwd")

    def test_wrap_text(self):
        lines = wrap_text("hello world this is a test", 10)
        self.assertTrue(all(len(line) <= 10 for line in lines))
        self.assertEqual(" ".join(lines), "hello world this is a test")


class TestConfig(unittest.TestCase):
    def test_deep_merge(self):
        merged = deep_merge({"a": {"x": 1, "y": 2}, "b": 1}, {"a": {"x": 9}})
        self.assertEqual(merged, {"a": {"x": 9, "y": 2}, "b": 1})

    def test_load_defaults_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["CODERO_MODEL"] = "test-model"
            try:
                cfg = load_config(Path(tmp))
                self.assertEqual(cfg["model"], "test-model")
                self.assertIn("agent", cfg)
                self.assertIn("max_steps", cfg["agent"])
            finally:
                del os.environ["CODERO_MODEL"]


class TestThemesBanner(unittest.TestCase):
    def test_all_builtins_paint(self):
        for name, data in BUILTIN_THEMES.items():
            theme = Theme(data)
            painted = theme.paint("hello", "primary")
            self.assertIn("hello", painted)
            self.assertTrue(theme.border_chars())

    def test_load_unknown_falls_back(self):
        self.assertEqual(load_theme("does-not-exist").name, "does-not-exist")

    def test_banner_sizes(self):
        big = get_banner(80)
        self.assertGreaterEqual(len(big), 6)  # block-letter art + tagline
        self.assertTrue(all(len(line) <= 80 for line in big))
        small = get_banner(30)
        self.assertTrue(small)
        self.assertTrue(all(len(line) <= 30 for line in small))
        self.assertEqual(get_banner(80, "off"), [])
        self.assertEqual(get_banner(20, "tiny")[0], "CODERO")


class TestTools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ctx = ToolContext(root=self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_read_edit(self):
        self.assertIn("wrote", execute_tool(self.ctx, "write_file",
                                            {"path": "a.txt", "content": "hello world"}))
        self.assertIn("hello world", execute_tool(self.ctx, "read_file", {"path": "a.txt"}))
        self.assertIn("edited", execute_tool(self.ctx, "edit_file",
                                             {"path": "a.txt", "old_text": "world", "new_text": "there"}))
        self.assertIn("hello there", execute_tool(self.ctx, "read_file", {"path": "a.txt"}))

    def test_edit_requires_unique_match(self):
        execute_tool(self.ctx, "write_file", {"path": "b.txt", "content": "x x"})
        result = execute_tool(self.ctx, "edit_file",
                              {"path": "b.txt", "old_text": "x", "new_text": "y"})
        self.assertIn("matches 2 places", result)

    def test_search_and_list(self):
        execute_tool(self.ctx, "write_file", {"path": "c.py", "content": "def main():\n    pass"})
        self.assertIn("c.py:1", execute_tool(self.ctx, "search_text", {"query": "def main"}))
        self.assertIn("c.py", execute_tool(self.ctx, "list_dir", {"path": "."}))

    def test_tool_escape_refused(self):
        result = execute_tool(self.ctx, "read_file", {"path": "../secret.txt"})
        self.assertIn("error", result)

    def test_blocked_command_refused(self):
        result = execute_tool(self.ctx, "run_command", {"command": "rm -rf /"})
        self.assertIn("refused", result)

    def test_delete_and_undo_snapshot(self):
        execute_tool(self.ctx, "write_file", {"path": "d.txt", "content": "data"})
        execute_tool(self.ctx, "delete_file", {"path": "d.txt"})
        self.assertFalse((self.root / "d.txt").exists())
        self.assertTrue(self.ctx.undo_stack)


class TestAgentMock(unittest.TestCase):
    def test_mock_agent_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text("print('hi')\n")
            cfg = load_config(root)
            events = []
            agent = Agent(root, cfg, MockProvider(),
                          confirm_fn=lambda name, args: True,
                          on_event=events.append)
            agent.run_turn("hello, show me the project")
            kinds = [e["type"] for e in events]
            self.assertIn("tool_call", kinds)
            self.assertIn("assistant_done", kinds)
            self.assertTrue(any(m["role"] == "tool" for m in agent.history))

    def test_mock_write_sequence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(root)
            agent = Agent(root, cfg, MockProvider(), confirm_fn=lambda n, a: True)
            agent.run_turn("please write a demo file")
            self.assertTrue((root / "CODERO_DEMO.md").exists())

    def test_create_provider_mock(self):
        cfg = load_config(Path.cwd())
        self.assertIsInstance(create_provider(cfg, {"provider": "mock"}), MockProvider)


class TestSessions(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            cfg["sessions_dir"] = tmp
            history = [{"role": "user", "content": "hi"}]
            path = save_session(cfg, history, {"id": "test-1"})
            self.assertTrue(path.is_file())
            loaded = load_session(cfg, "test-1")
            self.assertEqual(loaded["history"], history)


if __name__ == "__main__":
    unittest.main()
