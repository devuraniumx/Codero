"""Build/Plan agent modes, compaction and session helpers.

Run with:  python3 -m unittest discover -s tests -v
"""
import tempfile
import unittest
from pathlib import Path

from codero.agent import Agent
from codero.config import load_config
from codero.providers import MockProvider
from codero.session import delete_session, list_sessions, save_session
from codero.tools import READ_TOOLS


class FakeProvider:
    """Records the tool schemas it was offered; answers plainly."""

    def __init__(self):
        self.seen_tools: list[str] = []

    def chat(self, messages, tools, on_token=None, **kwargs):
        from codero.providers import Response
        self.seen_tools = [t["function"]["name"] for t in tools or []]
        return Response(text="done")


class TestAgentModes(unittest.TestCase):
    def test_build_mode_offers_all_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            fake = FakeProvider()
            agent = Agent(Path(tmp), cfg, fake)
            agent.run_turn("hi")
            self.assertIn("write_file", fake.seen_tools)
            self.assertIn("run_command", fake.seen_tools)

    def test_plan_mode_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            fake = FakeProvider()
            agent = Agent(Path(tmp), cfg, fake)
            agent.set_mode("plan")
            self.assertIn("PLAN MODE", agent.history[0]["content"])
            agent.run_turn("plan this")
            self.assertEqual(set(fake.seen_tools), set(READ_TOOLS))
            self.assertNotIn("write_file", fake.seen_tools)

    def test_set_mode_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            agent = Agent(Path(tmp), cfg, MockProvider())
            agent.set_mode("plan")
            self.assertEqual(agent.agent_mode, "plan")
            agent.set_mode("build")
            self.assertEqual(agent.agent_mode, "build")
            self.assertNotIn("PLAN MODE", agent.history[0]["content"])


class TestCompact(unittest.TestCase):
    def test_compact_replaces_history_with_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            events = []
            agent = Agent(Path(tmp), cfg, MockProvider(), on_event=events.append)
            agent.history.append({"role": "user", "content": "do X"})
            agent.history.append({"role": "assistant", "content": "did X"})
            agent.compact()
            self.assertEqual(len(agent.history), 2)
            self.assertIn("Compacted previous conversation", agent.history[1]["content"])
            self.assertTrue(any(e["type"] == "compact_done" for e in events))

    def test_compact_nothing_to_do(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            events = []
            agent = Agent(Path(tmp), cfg, MockProvider(), on_event=events.append)
            agent.compact()
            self.assertTrue(any(e["type"] == "error" for e in events))


class TestSessionHelpers(unittest.TestCase):
    def test_delete_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            cfg["sessions_dir"] = tmp
            save_session(cfg, [{"role": "user", "content": "hi"}], {"id": "sess-1"})
            self.assertEqual(len(list_sessions(cfg)), 1)
            self.assertTrue(delete_session(cfg, "sess-1"))
            self.assertEqual(list_sessions(cfg), [])
            self.assertFalse(delete_session(cfg, "sess-1"))


if __name__ == "__main__":
    unittest.main()
