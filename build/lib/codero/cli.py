"""Codero command-line interface.

    codero                      interactive TUI
    codero --demo                TUI with the key-free mock provider
    codero -p "fix the tests"    one-shot, print the answer
    codero --provider ollama --model qwen2.5-coder:7b
    codero --theme dracula --layout split
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .agent import Agent
from .config import load_config, write_default_config
from .providers import create_provider


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codero",
        description="Codero — a lightweight terminal AI coding agent.",
        epilog="Set CODERO_API_KEY (or OPENAI_API_KEY / ANTHROPIC_API_KEY) to use a hosted model, "
               "or run a local one: --provider ollama --model qwen2.5-coder:7b. "
               "Try the key-free demo with --demo.",
    )
    parser.add_argument("prompt", nargs="*", help="one-shot prompt (implies --print)")
    parser.add_argument("-p", "--print", action="store_true", dest="print_mode",
                        help="run once and print the answer, then exit")
    parser.add_argument("-C", "--dir", metavar="DIR", help="project directory (default: cwd)")
    parser.add_argument("--model", help="model name, e.g. gpt-4o-mini")
    parser.add_argument("--provider", help="openai | anthropic | ollama | lmstudio | mock")
    parser.add_argument("--base-url", help="API base URL (for local / compatible servers)")
    parser.add_argument("--api-key", help="API key (prefer the CODERO_API_KEY env var)")
    parser.add_argument("--theme", help="theme name (try: codero, dracula, gruvbox, nord, mono)")
    parser.add_argument("--layout", help="sidebar | chat | split | focus")
    parser.add_argument("--permission", help="yolo | confirm | strict")
    parser.add_argument("--no-banner", action="store_true", help="hide the ASCII banner")
    parser.add_argument("--demo", action="store_true", help="use the key-free mock provider")
    parser.add_argument("--config", help="path to a config JSON file")
    parser.add_argument("--init-config", action="store_true",
                        help="write a default user config file and exit")
    parser.add_argument("--list-themes", action="store_true", help="list available themes and exit")
    parser.add_argument("--version", action="version", version=f"codero {__version__}")
    return parser


def _confirm_prompt(name: str, arguments: dict) -> bool:
    """Terminal confirmation for --print mode."""
    print(f"\ncodero: allow {name}({arguments})? [y/N] ", end="", flush=True)
    try:
        return input().strip().lower() in ("y", "yes")
    except EOFError:
        return False


def run_print_mode(root: Path, cfg, provider, prompt: str) -> int:
    agent = Agent(root, cfg, provider,
                  confirm_fn=lambda name, args: _confirm_prompt(name, args)
                  if cfg.get("permission") != "yolo" and name not in {
                      "read_file", "list_dir", "search_text", "git_status", "git_diff"} else True,
                  on_event=lambda ev: _print_event(ev, cfg))
    agent.run_turn(prompt)
    return 0


def _print_event(ev: dict, cfg) -> None:
    kind = ev.get("type")
    if kind == "tool_call":
        print(f"⚒ {ev['name']}({ev['arguments']})", flush=True)
    elif kind == "tool_result":
        print(f"  → {ev['result'][:2000]}", flush=True)
    elif kind == "assistant_done":
        print(f"\n{ev.get('text', '')}", flush=True)
    elif kind == "error":
        print(f"\n✗ {ev.get('text', '')}", file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.init_config:
        print(f"wrote {write_default_config()}")
        return 0
    if args.list_themes:
        from .config import user_themes_dir
        from .themes import available_theme_names
        for name in available_theme_names([user_themes_dir()]):
            print(name)
        return 0

    root = Path(args.dir).expanduser().resolve() if args.dir else Path.cwd()
    if not root.is_dir():
        print(f"codero: not a directory: {root}", file=sys.stderr)
        return 2

    overrides: dict = {}
    for key, value in (("model", args.model), ("provider", args.provider),
                       ("base_url", args.base_url), ("api_key", args.api_key),
                       ("theme", args.theme), ("layout", args.layout),
                       ("permission", args.permission)):
        if value:
            overrides[key] = value
    if args.no_banner:
        overrides["banner"] = "off"
    if args.demo:
        overrides["provider"] = "mock"
        overrides.setdefault("model", "codero-mock")
    if args.config:
        import os
        os.environ["CODERO_CONFIG"] = args.config

    cfg = load_config(root, overrides)
    provider = create_provider(cfg)

    prompt = " ".join(args.prompt).strip()
    if args.print_mode or prompt or not sys.stdin.isatty():
        if not prompt:
            print("codero: --print needs a prompt: codero -p \"your task\"", file=sys.stderr)
            return 2
        return run_print_mode(root, cfg, provider, prompt)

    from .tui import App
    App(root, cfg, provider, Agent(root, cfg, provider)).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
