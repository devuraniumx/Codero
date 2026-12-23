"""Configuration: JSON files + environment, merged in a sane order.

Precedence (lowest → highest):
    built-in defaults
    ~/.config/codero/config.json          (XDG, or $CODERO_CONFIG)
    ./.codero/config.json / .codero.json  (project-local)
    CODERO_* environment variables
    CLI flags

Everything a user might want to customise lives here: provider, model,
theme, layout, borders, keybindings, permission mode, limits. No rebuild
needed — edit JSON, restart, or use ``/theme`` / ``/layout`` live.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

DEFAULT_KEYBINDINGS: dict[str, list[str]] = {
    "quit": ["ctrl-c"],
    "submit": ["enter", "ctrl-enter"],
    "newline": ["ctrl-j"],
    "clear_input": ["ctrl-u"],
    "delete_word": ["ctrl-w"],
    "kill_line": ["ctrl-k"],
    "home": ["ctrl-a"],
    "end": ["ctrl-e"],
    "history_prev": ["up"],
    "history_next": ["down"],
    "scroll_up": ["pageup"],
    "scroll_down": ["pagedown"],
    "toggle_sidebar": ["ctrl-s"],
    "toggle_tool_pane": ["ctrl-b"],
    "cycle_theme": ["ctrl-t"],
    "palette": ["ctrl-p"],
    "help": ["f1", "?"],
    "focus_next": ["tab"],
    "focus_prev": [],
    "clear_screen": ["ctrl-l"],
    "interrupt": ["ctrl-c"],
    "providers": ["ctrl-o"],
    "models": ["ctrl-m"],
    "cycle_agent": ["shift-tab"],
}

DEFAULTS: dict = {
    "provider": "openai",
    "model": "gpt-4o-mini",
    "base_url": "https://api.openai.com/v1",
    "api_key": "",
    "api_key_env": "OPENAI_API_KEY",
    # User-defined providers, managed from the TUI (/providers).
    # Each entry: {type, label, base_url, api_key_env, api_key, models, default_model}
    "providers": {},
    "theme": "codero",
    "layout": "chat",
    "banner": "auto",  # auto | big | small | tiny | off
    "permission": "confirm",  # yolo | confirm | strict
    "editor": os.environ.get("EDITOR", "vi"),
    "agent": {
        # Codero is limit-free by default: 0 means "no limit".
        # Set a positive number to cap again if you ever want to.
        "max_steps": 0,            # 0 = unlimited agent loop
        "temperature": 0.2,
        "max_tokens": 0,            # 0 = let the provider decide
        "context_chars": 0,        # 0 = never trim history
        "tool_output_chars": 0,    # 0 = return full tool output
        "command_timeout": 120,   # seconds; 0 = no timeout
        "search_files": 2000,      # files scanned by search_text
        "search_hits": 200,        # max search_text matches
        # Project instruction files, loaded in order into the system prompt.
        # AGENTS.md is the primary one (opencode-style); edit it freely.
        "instructions_files": ["AGENTS.md", ".codero/AGENTS.md", "CODERO.md"],
        "instructions_chars": 0,   # 0 = load instruction files in full
    },
    "ui": {
        "border": "rounded",  # overridden by theme unless set here
        "mouse": True,
        "auto_mobile": True,
        "sidebar_width": 28,
        "input_height": 3,
        "tool_pane": False,
        "status_bar": True,
        "spinner": True,
        "chat_history_cap": 0,  # 0 = keep every chat entry in memory
        "ignore": [".git", "node_modules", "__pycache__", ".venv", "dist", "build"],
    },
    "safety": {
        # Refuse destructive shell patterns (rm -rf /, mkfs, dd to /dev, …).
        # Set false only if you really want zero guardrails.
        "block_destructive": True,
    },
    "keybindings": DEFAULT_KEYBINDINGS,
    "sessions_dir": "",
    "history_file": "",
}


def deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge ``override`` into a copy of ``base``."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def user_config_path() -> Path:
    explicit = os.environ.get("CODERO_CONFIG")
    if explicit:
        return Path(explicit)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "codero" / "config.json"


def user_themes_dir() -> Path:
    return user_config_path().parent / "themes"


def sessions_dir(cfg: dict) -> Path:
    if cfg.get("sessions_dir"):
        return Path(cfg["sessions_dir"]).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "codero" / "sessions"


def history_file(cfg: dict) -> Path:
    if cfg.get("history_file"):
        return Path(cfg["history_file"]).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "codero" / "history"


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _apply_env(cfg: dict) -> dict:
    mapping = {
        "CODERO_PROVIDER": "provider",
        "CODERO_MODEL": "model",
        "CODERO_BASE_URL": "base_url",
        "CODERO_THEME": "theme",
        "CODERO_LAYOUT": "layout",
        "CODERO_PERMISSION": "permission",
    }
    for env_name, key in mapping.items():
        if os.environ.get(env_name):
            cfg[key] = os.environ[env_name]
    if os.environ.get("CODERO_API_KEY"):
        cfg["api_key"] = os.environ["CODERO_API_KEY"]
    return cfg


class Config(dict):
    """A plain dict with dotted-key access and provider key resolution."""

    def __init__(self, data: dict):
        super().__init__(data)

    def get_path(self, dotted: str, default=None):
        node: object = self
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def resolved_api_key(self) -> str:
        if self.get("api_key"):
            return str(self["api_key"])
        env_name = self.get("api_key_env") or "OPENAI_API_KEY"
        if os.environ.get(env_name):
            return os.environ[env_name]
        provider = str(self.get("provider", "")).lower()
        fallbacks = {
            "anthropic": "ANTHROPIC_API_KEY",
            "openai": "OPENAI_API_KEY",
            "ollama": "OLLAMA_API_KEY",
            "lmstudio": "OPENAI_API_KEY",
        }
        alt = fallbacks.get(provider)
        if alt and os.environ.get(alt):
            return os.environ[alt]
        return ""

    def theme_dirs(self) -> list[Path]:
        return [user_themes_dir()]


def load_config(root: Path | None = None, cli_overrides: dict | None = None) -> Config:
    cfg = copy.deepcopy(DEFAULTS)
    cfg = deep_merge(cfg, _read_json(user_config_path()))
    if root:
        for candidate in (Path(root) / ".codero" / "config.json", Path(root) / ".codero.json"):
            if candidate.is_file():
                cfg = deep_merge(cfg, _read_json(candidate))
                break
    cfg = _apply_env(cfg)
    if cli_overrides:
        clean = {k: v for k, v in cli_overrides.items() if v not in (None, "")}
        cfg = deep_merge(cfg, clean)
    # Local UI border setting beats the theme's border only if it was
    # explicitly changed from the default. Keep it simple: honour the
    # theme border unless the user set a non-default value in a file.
    return Config(cfg)


def save_user_patch(patch: dict) -> Path:
    """Persist a small patch (theme/layout/model/...) to the user config."""
    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = _read_json(path)
    merged = deep_merge(existing, patch)
    path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return path


def write_default_config() -> Path:
    path = user_config_path()
    if path.is_file():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    sample = copy.deepcopy(DEFAULTS)
    # Drop the machine-dependent defaults so the file stays readable.
    sample["editor"] = "vi"
    path.write_text(json.dumps(sample, indent=2) + "\n", encoding="utf-8")
    return path
