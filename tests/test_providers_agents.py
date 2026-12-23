"""Providers-in-TUI registry and AGENTS.md tests.

Run with:  python3 -m unittest discover -s tests -v
"""
import os
import tempfile
import unittest
from pathlib import Path

from codero.agent import Agent, load_instruction_files
from codero.config import load_config
from codero.providers import (OpenAICompatProvider, PRESETS, create_provider,
                              get_provider_def, provider_defs, provider_has_key)
from codero.tools import ToolContext, execute_tool


class TestProviderRegistry(unittest.TestCase):
    def test_presets_present(self):
        for pid in ("openai", "anthropic", "ollama", "groq", "deepseek", "google"):
            self.assertIn(pid, PRESETS)
            self.assertTrue(PRESETS[pid]["models"])

    def test_user_provider_shadows_preset(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            cfg["providers"]["openai"] = {"base_url": "https://example.test/v1",
                                          "models": ["mine-1"], "default_model": "mine-1"}
            defn = get_provider_def(cfg, "openai")
            self.assertEqual(defn["base_url"], "https://example.test/v1")
            self.assertEqual(defn["models"], ["mine-1"])
            self.assertEqual(defn["default_model"], "mine-1")

    def test_custom_provider_create(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            cfg["providers"]["myapi"] = {
                "type": "openai", "label": "My API", "base_url": "https://api.my.test/v1",
                "api_key_env": "MYAPI_KEY", "models": ["m1"], "default_model": "m1",
            }
            os.environ["MYAPI_KEY"] = "secret"
            try:
                provider = create_provider(cfg, {"provider": "myapi"})
            finally:
                del os.environ["MYAPI_KEY"]
            self.assertIsInstance(provider, OpenAICompatProvider)
            self.assertEqual(provider.model, "m1")
            self.assertEqual(provider.base_url, "https://api.my.test/v1")
            self.assertEqual(provider.api_key, "secret")

    def test_provider_has_key_local_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            self.assertTrue(provider_has_key(cfg, "ollama"))  # local
            os.environ["DEEPSEEK_API_KEY"] = "x"
            try:
                self.assertTrue(provider_has_key(cfg, "deepseek"))
            finally:
                del os.environ["DEEPSEEK_API_KEY"]
            self.assertFalse(provider_has_key(cfg, "deepseek"))

    def test_provider_defs_merges(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            cfg["providers"]["custom"] = {"type": "anthropic", "base_url": "https://c.test",
                                         "models": ["z"], "default_model": "z"}
            defs = provider_defs(cfg)
            self.assertIn("custom", defs)
            self.assertEqual(defs["custom"]["type"], "anthropic")


class TestAgentsMd(unittest.TestCase):
    def test_agents_md_loaded_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("# Agents\nUse tabs.\n")
            (root / "CODERO.md").write_text("# Legacy\n")
            cfg = load_config(root)
            loaded = load_instruction_files(root, cfg)
            self.assertEqual([name for name, _ in loaded], ["AGENTS.md", "CODERO.md"])
            self.assertIn("Use tabs", loaded[0][1])

    def test_custom_instruction_files_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "CUSTOM.md").write_text("custom instructions")
            cfg = load_config(root)
            cfg["agent"]["instructions_files"] = ["CUSTOM.md"]
            loaded = load_instruction_files(root, cfg)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0][0], "CUSTOM.md")

    def test_agent_system_prompt_includes_agents_md(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("MAGIC-TOKEN-123")
            cfg = load_config(root)
            agent = Agent(root, cfg, __import__("codero.providers", fromlist=["MockProvider"]).MockProvider())
            self.assertIn("MAGIC-TOKEN-123", agent.history[0]["content"])

    def test_refresh_system_prompt_picks_up_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("version one")
            cfg = load_config(root)
            agent = Agent(root, cfg, __import__("codero.providers", fromlist=["MockProvider"]).MockProvider())
            (root / "AGENTS.md").write_text("version two")
            agent.refresh_system_prompt()
            self.assertIn("version two", agent.history[0]["content"])


class TestNoLimits(unittest.TestCase):
    def test_defaults_are_unlimited(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            self.assertEqual(cfg["agent"]["max_steps"], 0)
            self.assertEqual(cfg["agent"]["context_chars"], 0)
            self.assertEqual(cfg["agent"]["tool_output_chars"], 0)

    def test_trim_history_noop_when_unlimited(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            agent = Agent(root := Path(tmp), cfg,
                          __import__("codero.providers", fromlist=["MockProvider"]).MockProvider())
            agent.history.append({"role": "user", "content": "x" * 5000})
            before = len(agent.history)
            agent.trim_history()
            self.assertEqual(len(agent.history), before)

    def test_unlimited_loop_terminates_on_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            agent = Agent(Path(tmp), cfg,
                          __import__("codero.providers", fromlist=["MockProvider"]).MockProvider(),
                          confirm_fn=lambda n, a: True)
            agent.run_turn("hello")
            self.assertTrue(any(m["role"] == "tool" for m in agent.history))

    def test_tool_cap_zero_returns_full_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = ToolContext(root=Path(tmp), max_output_chars=0)
            self.assertEqual(ctx.cap("x" * 100_000), "x" * 100_000)
            result = execute_tool(ctx, "run_command", {"command": "python3 -c \"print('y'*5000)\""})
            self.assertIn("y" * 5000, result)


if __name__ == "__main__":
    unittest.main()
