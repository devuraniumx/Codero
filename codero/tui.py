"""The Codero TUI — hand-rolled ANSI engine, zero dependencies.

Design goals: low RAM (no widget tree, diff-based redraws), touch
friendly (SGR mouse: tap, scroll, drag the sidebar divider, clickable
header chips), and fully customisable (themes, layouts, borders,
symbols, keybindings all come from config).
"""
from __future__ import annotations

import codecs
import json
import os
import queue
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__, banner as banner_mod
from .agent import AGENTS_TEMPLATE, load_instruction_files
from .config import history_file, save_user_patch, user_config_path
from .providers import (create_provider, get_provider_def, provider_defs,
                        provider_has_key)
from .session import (delete_session, list_sessions, load_session, new_session_id, save_session)
from .themes import Theme, available_theme_names, load_theme
from .tools import TOOLS, execute_tool
from .utils import display_width, is_ignored, list_project_files, relative, safe_join, truncate, wrap_text

MOUSE_ON = "\x1b[?1006h\x1b[?1000h"
MOUSE_OFF = "\x1b[?1006l\x1b[?1000l"
PASTE_ON = "\x1b[?2004h"
PASTE_OFF = "\x1b[?2004l"
ALT_ON = "\x1b[?1049h"
ALT_OFF = "\x1b[?1049l"
HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"


# ------------------------------------------------------------------ input
class InputParser:
    """Turn raw terminal bytes into key / char / paste / mouse events."""

    def __init__(self):
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._pending = ""
        self._in_paste = False
        self._paste_buf = ""

    def feed(self, data: bytes) -> list[tuple]:
        events: list[tuple] = []
        self._pending += self._decoder.decode(data)
        events.extend(self._drain())
        return events

    def _drain(self) -> list[tuple]:
        events: list[tuple] = []
        while self._pending:
            if self._in_paste:
                end = self._pending.find("\x1b[201~")
                if end < 0:
                    self._paste_buf += self._pending
                    self._pending = ""
                    break
                self._paste_buf += self._pending[:end]
                self._pending = self._pending[end + 6:]
                self._in_paste = False
                events.append(("paste", self._paste_buf))
                self._paste_buf = ""
                continue
            if self._pending.startswith("\x1b[200~"):
                self._in_paste = True
                self._pending = self._pending[6:]
                continue
            if self._pending.startswith("\x1b"):
                consumed, event = self._parse_escape()
                if consumed == 0:  # incomplete sequence, wait for more bytes
                    break
                self._pending = self._pending[consumed:]
                if event:
                    events.append(event)
                continue
            ch = self._pending[0]
            self._pending = self._pending[1:]
            events.append(self._key_for_char(ch))
        return events

    def _parse_escape(self) -> tuple[int, tuple | None]:
        s = self._pending
        if len(s) < 2:
            return 0, None
        if s[1] == "[":  # CSI
            m = re.match(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])", s)
            if m:
                button, x, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if button & 64:  # wheel
                    kind = "wheel_up" if button & 1 == 0 else "wheel_down"
                elif m.group(4) == "m":
                    kind = "release"
                else:
                    kind = "drag" if button & 32 else "press"
                return len(m.group(0)), ("mouse", {"kind": kind, "button": button, "x": x, "y": y})
            m = re.match(r"\x1b\[(\d+)?([A-Za-z~])", s)
            if not m:
                return 0, None
            code, final = m.group(1), m.group(2)
            names = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end"}
            if final in names:
                return len(m.group(0)), ("key", names[final])
            if final == "~":
                names_tilde = {"1": "home", "3": "delete", "4": "end", "5": "pageup", "6": "pagedown"}
                return len(m.group(0)), ("key", names_tilde.get(code or "", ""))
            if final == "Z":
                return len(m.group(0)), ("key", "shift-tab")
            return len(m.group(0)), None
        if s[1] == "O":  # SS3 (arrows / F keys)
            if len(s) < 3:
                return 0, None
            names = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end",
                     "P": "f1", "Q": "f2", "R": "f3", "S": "f4"}
            return 2, ("key", names.get(s[2], ""))
        return 1, ("key", "esc")  # bare ESC (or alt+char fallback)

    @staticmethod
    def _key_for_char(ch: str) -> tuple:
        if ch == "\r":
            return ("key", "enter")
        if ch == "\n":
            return ("key", "ctrl-j")
        if ch == "\t":
            return ("key", "tab")
        if ch in ("\x7f", "\x08"):
            return ("key", "backspace")
        if ch == "\x1b":
            return ("key", "esc")
        if ord(ch) < 32:
            return ("key", f"ctrl-{chr(ord(ch) + 96)}")
        return ("char", ch)


class ConfirmRequest:
    """Shared between the agent thread (waiting) and the TUI (answering)."""

    def __init__(self, name: str, arguments: dict):
        self.name = name
        self.arguments = arguments
        self.event = threading.Event()
        self.decision = False


# ------------------------------------------------------------------- app
class App:
    """Screen-based TUI: home, chat, providers, models, settings,
    themes, sessions and help are separate pages. Form and palette
    are modal overlays; the chat page is the only one with panes."""

    SCREENS = ("home", "chat", "providers", "models", "settings",
               "themes", "sessions", "help")

    def __init__(self, root: Path, cfg, provider, agent):
        self.root = Path(root)
        self.cfg = cfg
        self.provider = provider
        self.agent = agent
        self.theme: Theme = load_theme(str(cfg.get("theme", "codero")), cfg.theme_dirs())
        self.running = True
        self.events: queue.Queue = queue.Queue()
        self.parser = InputParser()
        self.width, self.height = shutil.get_terminal_size((80, 24))
        self.resized = False
        self.dirty = True
        self.prev_screen: list[str] | None = None
        self._cursor_xy: tuple[int, int] | None = None
        self._last_render = 0.0
        self._old_termios = None
        self._fd = sys.stdin.fileno() if sys.stdin.isatty() else None

        # navigation
        self.screen = "home"
        self.prev_screen_name = "home"
        self.home_zones: list[tuple[int, int, int, int, str]] = []
        self.settings_index = 0
        self.theme_index = 0
        self.session_index = 0

        # chat state
        self.chat: list[dict] = []
        self.chat_scroll = 0
        self.streaming: dict | None = None
        self.busy = False
        self.busy_since = 0.0
        self.session_id = new_session_id()
        self._last_autosave = 0.0

        # input state
        self.input_text = ""
        self.input_cursor = 0
        self.input_placeholder = "Ask anything…"
        self.input_history: list[str] = []
        self._hist_index: int | None = None
        self._hist_draft = ""
        self._load_history()

        # chat panes
        self.focus = "input"
        self.show_sidebar = str(cfg.get("layout", "chat")) == "sidebar"
        self.show_tool_pane = bool(cfg.get_path("ui.tool_pane", False))
        self.files: list[Path] = []
        self.sidebar_index = 0
        self.sidebar_scroll = 0
        self.tool_text = ""
        self.tool_scroll = 0
        self._last_click: tuple[int, int, float] | None = None
        self._dragging_divider = False
        self.regions: dict[str, tuple[int, int, int, int]] = {}
        self.click_zones: list[tuple[int, int, int, int, str]] = []

        # overlays
        self.overlay: dict | None = None  # {"type": "palette"|"form"}
        self.confirm: ConfirmRequest | None = None
        self.help_scroll = 0
        self.palette_query = ""
        self.palette_index = 0
        self.provider_index = 0
        self.model_index = 0
        self.form: dict | None = None

        agent.on_event = self.events.put
        self._refresh_files()

    # ------------------------------------------------------------ setup
    def _load_history(self) -> None:
        try:
            lines = history_file(self.cfg).read_text(encoding="utf-8").splitlines()
            self.input_history = [line for line in lines if line.strip()][-200:]
        except OSError:
            pass

    def _save_history_line(self, line: str) -> None:
        try:
            path = history_file(self.cfg)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    def _refresh_files(self) -> None:
        self.files = list_project_files(self.root, max_files=400)
        self.sidebar_index = max(0, min(self.sidebar_index, len(self.files) - 1))

    def _is_configured(self) -> bool:
        return provider_has_key(self.cfg, str(self.cfg.get("provider", "openai")))

    def _go(self, screen: str) -> None:
        if screen != self.screen:
            self.prev_screen_name = self.screen
        self.screen = screen
        self.focus = "input"
        self.overlay = None
        self.form = None
        self.input_placeholder = {
            "home": 'Ask anything…  "Fix a TODO in the codebase"',
            "chat": ("Describe what to plan…" if self.agent.agent_mode == "plan"
                     else "Message Codero…"),
        }.get(screen, "")
        self.dirty = True

    def _back(self) -> None:
        target = self.prev_screen_name if self.prev_screen_name != self.screen else "home"
        self._go(target)

    # ------------------------------------------------------------ chat
    def _append_chat(self, entry: dict) -> None:
        self.chat.append(entry)
        cap = int(self.cfg.get_path("ui.chat_history_cap", 0) or 0)
        if cap > 0 and len(self.chat) > cap:  # 0 = unlimited
            self.chat = [e for e in self.chat if e["kind"] != "banner"][-cap:]
        self.chat_scroll = 0

    def _finalize_streaming(self) -> None:
        self.streaming = None

    def handle_event(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "turn_start":
            self.busy = True
            self.busy_since = time.time()
            self.chat_scroll = 0
        elif kind == "token":
            if self.streaming is None:
                self.streaming = {"kind": "assistant", "text": ""}
                self._append_chat(self.streaming)
            self.streaming["text"] += ev.get("text", "")
        elif kind == "assistant_done":
            if self.streaming is not None:
                if not self.streaming["text"]:
                    self.streaming["text"] = ev.get("text", "")
                self._finalize_streaming()
            else:
                self._append_chat({"kind": "assistant", "text": ev.get("text", "")})
        elif kind == "tool_call":
            self._finalize_streaming()
            entry = {"kind": "tool", "name": ev["name"], "arguments": ev["arguments"], "result": "…"}
            self._append_chat(entry)
            self.tool_text = f"{ev['name']}({json.dumps(ev['arguments'])})"
            self.tool_scroll = 0
        elif kind == "tool_result":
            self.tool_text = f"{ev['name']}({json.dumps(ev['arguments'])})\n\n{ev['result']}"
            self.tool_scroll = 0
            for entry in reversed(self.chat):
                if entry["kind"] == "tool" and entry.get("name") == ev["name"]:
                    entry["result"] = ev["result"]
                    break
        elif kind == "tool_denied":
            self.tool_text = f"{ev['name']} — denied by user"
            for entry in reversed(self.chat):
                if entry["kind"] == "tool" and entry.get("name") == ev["name"]:
                    entry["result"] = "denied by user"
                    break
        elif kind == "error":
            self._finalize_streaming()
            self._append_chat({"kind": "error", "text": ev.get("text", "")})
            self.busy = False
        elif kind == "turn_done":
            self._finalize_streaming()
            self.busy = False
            self._autosave()
        elif kind == "agent_mode":
            self.input_placeholder = ("Describe what to plan…" if ev["mode"] == "plan"
                                      else "Message Codero…")
        elif kind == "compact_done":
            self.busy = False
            self._append_chat({"kind": "system",
                               "text": f"session compacted ({ev.get('messages', 0)} messages → summary)"})
        self.dirty = True

    def _autosave(self) -> None:
        now = time.time()
        if now - self._last_autosave < 1:
            return
        self._last_autosave = now
        try:
            save_session(self.cfg, self.agent.history,
                         {"id": self.session_id, "model": getattr(self.provider, "model", "")})
        except OSError:
            pass

    # --------------------------------------------------------- sessions
    def _new_session(self) -> None:
        self.agent.history = self.agent.history[:1]
        self.agent.turns = 0
        self.agent.tool_ctx.undo_stack.clear()
        self.agent.refresh_system_prompt()
        self.session_id = new_session_id()
        self.chat = []
        self.streaming = None
        self.busy = False
        self.chat_scroll = 0

    def _resume_session(self, session_id: str) -> None:
        try:
            data = load_session(self.cfg, session_id)
        except (FileNotFoundError, OSError, KeyError, json.JSONDecodeError) as exc:
            self._append_chat({"kind": "error", "text": f"resume failed: {exc}"})
            return
        self.agent.history = data["history"]
        self.session_id = data["id"]
        self.chat = []
        self._append_chat({"kind": "system",
                           "text": f"resumed session {data['id']} ({len(data['history'])} messages)"})
        self._go("chat")

    def _delete_session(self, session_id: str) -> None:
        if delete_session(self.cfg, session_id):
            self._append_chat({"kind": "system", "text": f"deleted session {session_id}"})
        else:
            self._append_chat({"kind": "error", "text": f"could not delete session {session_id}"})
        self.dirty = True

    def _cycle_agent(self) -> None:
        self.agent.set_mode("plan" if self.agent.agent_mode == "build" else "build")
        self._append_chat({"kind": "system",
                           "text": f"agent: {self.agent.agent_mode} ({'read-only' if self.agent.agent_mode == 'plan' else 'full tools'})"})
        self.dirty = True

    def _compact(self) -> None:
        if self.busy:
            return
        self.busy = True
        threading.Thread(target=self._compact_thread, daemon=True).start()

    def _compact_thread(self) -> None:
        try:
            self.agent.compact()
        except Exception as exc:  # pragma: no cover - defensive
            self.events.put({"type": "error", "text": f"compact crashed: {exc}"})

    # --------------------------------------------------------- actions
    def action_for(self, key_name: str) -> str | None:
        for action, keys in (self.cfg.get("keybindings") or {}).items():
            if key_name in keys:
                return action
        return None

    def _confirm_fn(self, name: str, arguments: dict) -> bool:
        request = ConfirmRequest(name, arguments)
        self.confirm = request
        self.dirty = True
        while not request.event.wait(0.1):
            if self.agent.interrupt.is_set():
                request.decision = False
                break
        self.confirm = None
        self.dirty = True
        return request.decision

    def do_submit(self) -> None:
        text = self.input_text.strip()
        self.input_text, self.input_cursor = "", 0
        self._hist_index = None
        if not text:
            if self.screen == "home":
                self._new_session()
                self._go("chat")
            return
        self.input_history.append(text)
        self._save_history_line(text)
        if text.startswith("/"):
            cmd = text[1:].split(maxsplit=1)[0].lower()
            # Navigation commands open their page; everything else runs in
            # chat so its output is visible.
            if self.screen == "home" and cmd not in (
                    "help", "h", "?", "providers", "connect", "provider",
                    "models", "theme", "themes", "settings", "sessions",
                    "history", "home", "quit", "exit", "new", "add-provider"):
                self._new_session()
                self._go("chat")
            self._run_slash(text)
            self.dirty = True
            return
        if self.screen == "home":
            self._new_session()
            self._go("chat")
        if self.busy:
            self._append_chat({"kind": "system", "text": "busy — wait for the current turn, or press Ctrl+C to interrupt"})
            self.dirty = True
            return
        if not self._is_configured():
            self._append_chat({
                "kind": "system",
                "text": "No API key configured. Open the provider manager with Ctrl+O "
                        "(or /providers) and connect a provider — or run a local "
                        "model, or try `codero --demo`.",
            })
            self.dirty = True
            return
        self._append_chat({"kind": "user", "text": text})
        self.chat_scroll = 0
        self.agent.confirm_fn = self._confirm_fn
        self.agent.reset_interrupt()
        threading.Thread(target=self._agent_thread, args=(text,), daemon=True).start()

    def _agent_thread(self, text: str) -> None:
        try:
            self.agent.run_turn(text)
        except Exception as exc:  # pragma: no cover - defensive
            self.events.put({"type": "error", "text": f"agent crashed: {exc}"})

    # ------------------------------------------------------------ slash
    def _run_slash(self, text: str) -> None:
        parts = text[1:].split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd in ("quit", "exit"):
            self.running = False
        elif cmd == "home":
            self._go("home")
        elif cmd == "new":
            self._new_session()
            self._go("chat")
        elif cmd == "clear":
            self.chat = []
            self.chat_scroll = 0
        elif cmd in ("providers", "connect", "provider"):
            if arg:
                self._activate_provider(arg)
            else:
                self.provider_index = 0
                self._go("providers")
        elif cmd in ("models", "model"):
            if cmd == "model" and arg:
                self._set_model(arg)
            else:
                self.model_index = 0
                self._go("models")
        elif cmd == "add-provider":
            self._open_provider_form()
        elif cmd in ("themes", "theme"):
            if arg and arg in available_theme_names(self.cfg.theme_dirs()):
                self._set_theme(arg)
            elif arg:
                self._append_chat({"kind": "error", "text": f"unknown theme {arg!r}"})
            else:
                self.theme_index = 0
                self._go("themes")
        elif cmd == "layout":
            if arg:
                self.cfg["layout"] = arg
                save_user_patch({"layout": arg})
                self.show_sidebar = arg == "sidebar"
                self._append_chat({"kind": "system", "text": f"layout: {arg}"})
            else:
                self._cycle_layout()
        elif cmd == "settings":
            self._go("settings")
        elif cmd == "sessions":
            self.session_index = 0
            self._go("sessions")
        elif cmd == "help":
            self.help_scroll = 0
            self._go("help")
        elif cmd == "permission":
            if arg in ("yolo", "confirm", "strict"):
                self.cfg["permission"] = arg
                save_user_patch({"permission": arg})
                self._append_chat({"kind": "system", "text": f"permission: {arg}"})
            else:
                self._append_chat({"kind": "system", "text": f"permission: {self.cfg.get('permission')} (yolo|confirm|strict)"})
        elif cmd == "banner":
            if arg in ("auto", "big", "small", "tiny", "off"):
                self.cfg["banner"] = arg
                save_user_patch({"banner": arg})
        elif cmd in ("agent", "build", "plan"):
            self.agent.set_mode("plan" if cmd == "plan" else "build")
            self._append_chat({"kind": "system",
                               "text": f"agent: {self.agent.agent_mode} ({'read-only' if self.agent.agent_mode == 'plan' else 'full tools'})"})
        elif cmd == "compact":
            self._compact()
        elif cmd == "undo":
            self._append_chat({"kind": "system", "text": self.agent.undo()})
        elif cmd == "diff":
            result = execute_tool(self.agent.tool_ctx, "git_diff", {})
            self._append_chat({"kind": "system", "text": f"git diff --stat:\n{result}"})
        elif cmd == "files":
            self.show_sidebar = not self.show_sidebar
            self._refresh_files()
        elif cmd == "tools":
            self._append_chat({"kind": "system",
                               "text": "tools: " + ", ".join(t.name for t in TOOLS)})
        elif cmd == "init":
            target = self.root / "AGENTS.md"
            if target.is_file() and arg != "force":
                self._append_chat({"kind": "system", "text": "AGENTS.md already exists (use /init force to overwrite, or /editor to edit)"})
            else:
                target.write_text(AGENTS_TEMPLATE, encoding="utf-8")
                self.agent.refresh_system_prompt()
                self._append_chat({"kind": "system", "text": "created AGENTS.md — fill it in to teach the agent your project (edit with /editor)"})
        elif cmd in ("agents", "editor"):
            if cmd == "agents":
                loaded = load_instruction_files(self.root, self.cfg)
                self.agent.refresh_system_prompt()
                if not loaded:
                    self._append_chat({"kind": "system", "text": "no instruction files found — /init creates an AGENTS.md template"})
                else:
                    self._append_chat({"kind": "system", "text": "instruction files loaded into the system prompt:\n"
                                       + "\n".join(f"  • {name} ({len(content)} chars)" for name, content in loaded)})
            else:
                self._edit_agents_file()
        elif cmd == "save":
            path = save_session(self.cfg, self.agent.history,
                                {"id": self.session_id, "model": getattr(self.provider, "model", "")})
            self._append_chat({"kind": "system", "text": f"saved session {path}"})
        elif cmd == "load":
            if not arg:
                self._append_chat({"kind": "system", "text": "usage: /load <session-id-prefix>  (or open /sessions)"})
            else:
                self._resume_session(arg)
        elif cmd == "history":
            self.session_index = 0
            self._go("sessions")
        elif cmd == "status":
            self._append_chat({"kind": "system", "text": self._status_text()})
        elif cmd == "config":
            self._append_chat({"kind": "system",
                               "text": f"user config: {user_config_path()}\n" + json.dumps(self.cfg, indent=1)[:3000]})
        elif cmd == "version":
            self._append_chat({"kind": "system", "text": f"codero {__version__}"})
        else:
            self._append_chat({"kind": "error", "text": f"unknown command /{cmd} — try /help"})

    def _status_text(self) -> str:
        pid = str(self.cfg.get("provider", "openai"))
        return (f"root: {self.root}\nprovider: {pid} ({type(self.provider).__name__})  model: {getattr(self.provider, 'model', '?')}\n"
                f"agent: {self.agent.agent_mode}  api key: {'set' if provider_has_key(self.cfg, pid) else 'not set'}  permission: {self.cfg.get('permission')}\n"
                f"theme: {self.theme.name}  layout: {self.cfg.get('layout')}  banner: {self.cfg.get('banner')}\n"
                f"turns: {self.agent.turns}  tokens: in={self.agent.total_usage['input']} out={self.agent.total_usage['output']}  session: {self.session_id}")

    def _set_theme(self, name: str) -> None:
        self.cfg["theme"] = name
        self.theme = load_theme(name, self.cfg.theme_dirs())
        save_user_patch({"theme": name})
        self._append_chat({"kind": "system", "text": f"theme: {name}"})

    def _cycle_theme(self) -> None:
        names = available_theme_names(self.cfg.theme_dirs())
        try:
            current = names.index(self.theme.name)
        except ValueError:
            current = -1
        self._set_theme(names[(current + 1) % len(names)])

    def _cycle_layout(self) -> None:
        layouts = ["sidebar", "chat", "split", "focus"]
        try:
            current = layouts.index(str(self.cfg.get("layout", "chat")))
        except ValueError:
            current = -1
        nxt = layouts[(current + 1) % len(layouts)]
        self.cfg["layout"] = nxt
        self.show_sidebar = nxt == "sidebar"
        save_user_patch({"layout": nxt})
        self._append_chat({"kind": "system", "text": f"layout: {nxt}"})

    # ------------------------------------------- providers & models (TUI)
    def _activate_provider(self, provider_id: str) -> None:
        pid = str(provider_id).lower()
        defn = get_provider_def(self.cfg, pid)
        if not defn:
            self._append_chat({"kind": "error", "text": f"unknown provider {pid!r} — open the provider manager (Ctrl+O) to add a custom one"})
            return
        model = defn.get("default_model") or getattr(self.provider, "model", "") or ""
        self.cfg["provider"] = pid
        if model:
            self.cfg["model"] = model
        try:
            self.provider = create_provider(self.cfg)
        except Exception as exc:
            self._append_chat({"kind": "error", "text": f"could not create provider {pid}: {exc}"})
            return
        self.agent.provider = self.provider
        save_user_patch({"provider": pid, **({"model": model} if model else {})})
        state = "ready" if provider_has_key(self.cfg, pid) else "no API key yet — set it with Ctrl+O or an env var"
        self._append_chat({"kind": "system", "text": f"provider: {defn.get('label', pid)} ({pid}) · model: {getattr(self.provider, 'model', model)} · {state}"})
        self.dirty = True

    def _set_model(self, model: str) -> None:
        if not model:
            return
        self.provider.model = model
        self.cfg["model"] = model
        save_user_patch({"model": model})
        self._append_chat({"kind": "system", "text": f"model: {model}"})
        self.dirty = True

    def _provider_items(self) -> list[dict]:
        return list(provider_defs(self.cfg).values())

    def _model_items(self) -> list[str]:
        defn = get_provider_def(self.cfg, str(self.cfg.get("provider", "openai"))) or {}
        models = list(defn.get("models") or [])
        current = getattr(self.provider, "model", "")
        if current and current not in models:
            models.insert(0, current)
        return models

    def _open_provider_form(self) -> None:
        self.form = {
            "kind": "provider",
            "title": " Add custom provider ",
            "fields": [
                ("id", "id (lowercase, e.g. myapi)", ""),
                ("label", "label", ""),
                ("type", "type: openai | anthropic", "openai"),
                ("base_url", "base URL", "https://"),
                ("api_key_env", "api key env var", ""),
                ("api_key", "api key (optional, stored locally)", ""),
                ("default_model", "default model", ""),
                ("models", "extra models (comma separated)", ""),
            ],
            "values": {"type": "openai"},
            "index": 0,
        }
        self.overlay = {"type": "form"}
        self.dirty = True

    def _open_add_model_form(self) -> None:
        self.form = {
            "kind": "model",
            "title": " Add model to current provider ",
            "fields": [("model", "model name", "")],
            "values": {},
            "index": 0,
        }
        self.overlay = {"type": "form"}
        self.dirty = True

    def _open_setting_form(self, key: str, label: str, default: str = "") -> None:
        self.form = {
            "kind": "setting",
            "setting_key": key,
            "title": f" Set {label} ",
            "fields": [(key, label, default)],
            "values": {},
            "index": 0,
        }
        self.overlay = {"type": "form"}
        self.dirty = True

    def _save_form(self) -> None:
        form = self.form or {}
        values = {}
        for key, _label, default in form.get("fields", []):
            values[key] = str(form.get("values", {}).get(key, default)).strip()
        self.form = None
        self.overlay = None
        if form.get("kind") == "model":
            self._set_model(values.get("model", ""))
            pid = str(self.cfg.get("provider", ""))
            defn = (self.cfg.get("providers") or {}).get(pid, {})
            if values.get("model") and values["model"] not in (defn.get("models") or []):
                defn = {**defn, "models": [*defn.get("models", []), values["model"]]}
                self.cfg["providers"][pid] = defn
                save_user_patch({"providers": self.cfg["providers"]})
            return
        if form.get("kind") == "setting":
            key = form.get("setting_key", "")
            if key == "temperature":
                try:
                    self.cfg.setdefault("agent", {})["temperature"] = float(values.get(key, ""))
                except ValueError:
                    self._append_chat({"kind": "error", "text": "temperature must be a number"})
                    return
            elif key == "editor":
                self.cfg["editor"] = values.get(key, "") or "vi"
            else:
                self.cfg[key] = values.get(key, "")
            save_user_patch({key: self.cfg[key]} if key != "temperature"
                            else {"agent": {"temperature": self.cfg["agent"]["temperature"]}})
            self._append_chat({"kind": "system", "text": f"{key}: {values.get(key, '')}"})
            return
        pid = values.get("id", "").lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", pid or ""):
            self._append_chat({"kind": "error", "text": "provider id must be lowercase letters, digits, '-' or '_' (e.g. myapi)"})
            return
        models = [m.strip() for m in values.get("models", "").split(",") if m.strip()]
        if values.get("default_model") and values["default_model"] not in models:
            models.insert(0, values["default_model"])
        self.cfg.setdefault("providers", {})[pid] = {
            "label": values.get("label") or pid,
            "type": "anthropic" if values.get("type") == "anthropic" else "openai",
            "base_url": values.get("base_url", ""),
            "api_key_env": values.get("api_key_env", ""),
            "api_key": values.get("api_key", ""),
            "models": models,
            "default_model": values.get("default_model", "") or (models[0] if models else ""),
        }
        save_user_patch({"providers": self.cfg["providers"]})
        self._activate_provider(pid)

    def _delete_provider(self, pid: str) -> None:
        user_providers = self.cfg.get("providers") or {}
        if pid not in user_providers:
            self._append_chat({"kind": "system", "text": f"{pid} is a built-in preset — it cannot be deleted (shadow it instead by adding a provider with the same id)"})
            return
        del user_providers[pid]
        self.cfg["providers"] = user_providers
        save_user_patch({"providers": user_providers})
        if str(self.cfg.get("provider")) == pid:
            self._activate_provider("openai")
        self._append_chat({"kind": "system", "text": f"deleted custom provider {pid}"})
        self.dirty = True

    def _edit_agents_file(self) -> None:
        target = self.root / "AGENTS.md"
        if not target.is_file():
            target.write_text(AGENTS_TEMPLATE, encoding="utf-8")
        editor = self.cfg.get("editor") or "vi"
        if self._fd is not None:
            try:
                import termios
                if self._old_termios is not None:
                    termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old_termios)
            except Exception:
                pass
            sys.stdout.write(MOUSE_OFF + PASTE_OFF + SHOW_CURSOR + ALT_OFF)
            sys.stdout.flush()
            try:
                subprocess.run([editor, str(target)])
            except OSError as exc:
                print(f"codero: could not launch editor {editor!r}: {exc}")
            self.prev_screen = None
            self._enter()
        else:
            subprocess.run([editor, str(target)])
        self.agent.refresh_system_prompt()
        self._append_chat({"kind": "system", "text": f"edited {target.name} — system prompt refreshed"})
        self.dirty = True

    # --------------------------------------------------------- input keys
    def _insert_char(self, ch: str) -> None:
        self.input_text = self.input_text[:self.input_cursor] + ch + self.input_text[self.input_cursor:]
        self.input_cursor += 1
        self._hist_index = None
        self.dirty = True

    def _backspace(self) -> None:
        if self.input_cursor > 0:
            self.input_text = self.input_text[:self.input_cursor - 1] + self.input_text[self.input_cursor:]
            self.input_cursor -= 1
            self.dirty = True

    def _delete_forward(self) -> None:
        if self.input_cursor < len(self.input_text):
            self.input_text = self.input_text[:self.input_cursor] + self.input_text[self.input_cursor + 1:]
            self.dirty = True

    def _history_nav(self, direction: int) -> None:
        if not self.input_history:
            return
        if self._hist_index is None:
            self._hist_draft = self.input_text
            self._hist_index = len(self.input_history) - 1 if direction < 0 else None
            if self._hist_index is None:
                return
        else:
            self._hist_index += direction
            if self._hist_index < 0:
                self._hist_index = 0
            elif self._hist_index >= len(self.input_history):
                self.input_text, self.input_cursor = self._hist_draft, len(self._hist_draft)
                self._hist_index = None
                self.dirty = True
                return
        self.input_text = self.input_history[self._hist_index]
        self.input_cursor = len(self.input_text)
        self.dirty = True

    def _focus_next(self, forward: bool) -> None:
        order = ["input", "chat"]
        if self.show_sidebar and self._effective_layout() == "sidebar":
            order.append("sidebar")
        if self.show_tool_pane and self.tool_text:
            order.append("toolpane")
        if self.focus not in order:
            self.focus = order[0]
        else:
            idx = order.index(self.focus)
            self.focus = order[(idx + (1 if forward else -1)) % len(order)]
        self.dirty = True

    def _effective_layout(self) -> str:
        if self.cfg.get_path("ui.auto_mobile", True) and self.width < 60:
            return "minimal"
        return str(self.cfg.get("layout", "chat"))

    def _answer_confirm(self, approved: bool) -> None:
        if self.confirm:
            self.confirm.decision = approved
            self.confirm.event.set()

    def _input_key(self, name: str, ch: str | None, action: str | None) -> None:
        """Shared editing for the home and chat input boxes."""
        if action == "submit":
            self.do_submit()
            return
        if action == "newline":
            self._insert_char("\n")
            return
        if action == "clear_input":
            self.input_text, self.input_cursor = "", 0
            self.dirty = True
            return
        if action == "delete_word":
            start = self.input_cursor
            while start > 0 and self.input_text[start - 1] == " ":
                start -= 1
            while start > 0 and self.input_text[start - 1] != " ":
                start -= 1
            self.input_text = self.input_text[:start] + self.input_text[self.input_cursor:]
            self.input_cursor = start
            self.dirty = True
            return
        if action == "kill_line":
            self.input_text = self.input_text[:self.input_cursor]
            self.dirty = True
            return
        if action == "home":
            self.input_cursor = 0
            self.dirty = True
            return
        if action == "end":
            self.input_cursor = len(self.input_text)
            self.dirty = True
            return
        if action == "history_prev":
            self._history_nav(-1)
            return
        if action == "history_next":
            self._history_nav(1)
            return
        if name == "left":
            self.input_cursor = max(0, self.input_cursor - 1)
            self.dirty = True
        elif name == "right":
            self.input_cursor = min(len(self.input_text), self.input_cursor + 1)
            self.dirty = True
        elif name == "backspace":
            self._backspace()
        elif name == "delete":
            self._delete_forward()
        elif name == "up":
            self._history_nav(-1)
        elif name == "down":
            self._history_nav(1)
        elif name == "esc":
            self.input_text, self.input_cursor = "", 0
            self.dirty = True
        elif ch:
            self._insert_char(ch)

    def handle_key(self, name: str, ch: str | None = None) -> None:
        if self.overlay and self.overlay["type"] == "palette":
            self._handle_palette_key(name, ch)
            return
        if self.overlay and self.overlay["type"] == "form":
            self._handle_form_key(name, ch)
            return
        if self.confirm:
            if ch in ("y", "Y"):
                self._answer_confirm(True)
            elif ch in ("n", "N") or name in ("esc",):
                self._answer_confirm(False)
            elif name in ("ctrl-c", "ctrl-d"):
                self._answer_confirm(False)
            self.dirty = True
            return

        action = self.action_for(name)
        # Global: quit / interrupt.
        if action in ("quit", "interrupt") or name == "ctrl-c":
            if self.busy:
                self.agent.interrupt.set()
                self._append_chat({"kind": "system", "text": "interrupting…"})
            elif self.input_text:
                self.input_text, self.input_cursor = "", 0
            else:
                self.running = False
            self.dirty = True
            return
        if name == "ctrl-d" and not self.busy and not self.input_text:
            self.running = False
            return
        # Global: cycle agent (shift+tab) and quick page jumps.
        if action == "cycle_agent" or name == "shift-tab":
            if self.screen in ("home", "chat"):
                self._cycle_agent()
            self.dirty = True
            return
        if action == "providers":
            self.provider_index = 0
            self._go("providers")
            return
        if action == "models":
            self.model_index = 0
            self._go("models")
            return
        if action == "palette":
            self.overlay = {"type": "palette"}
            self.palette_query, self.palette_index = "", 0
            self.dirty = True
            return
        if action == "help":
            self.help_scroll = 0
            self._go("help")
            return
        if action == "scroll_up":
            self.chat_scroll += max(1, self.height // 3)
            self.dirty = True
            return
        if action == "scroll_down":
            self.chat_scroll = max(0, self.chat_scroll - max(1, self.height // 3))
            self.dirty = True
            return

        if self.screen == "home":
            self._input_key(name, ch, action)
            return
        if self.screen == "chat":
            self._chat_key(name, ch, action)
            return
        if self.screen == "providers":
            self._handle_providers_key(name, ch)
            return
        if self.screen == "models":
            self._handle_models_key(name, ch)
            return
        if self.screen == "settings":
            self._handle_settings_key(name, ch)
            return
        if self.screen == "themes":
            self._handle_themes_key(name, ch)
            return
        if self.screen == "sessions":
            self._handle_sessions_key(name, ch)
            return
        if self.screen == "help":
            if name in ("esc", "enter", "f1") or ch in ("q", "?"):
                self._back()
            elif name == "down":
                self.help_scroll += 1
            elif name == "up":
                self.help_scroll = max(0, self.help_scroll - 1)
            self.dirty = True
            return

    def _chat_key(self, name: str, ch: str | None, action: str | None) -> None:
        if action == "toggle_sidebar":
            self.show_sidebar = not self.show_sidebar
            self.dirty = True
            return
        if action == "toggle_tool_pane":
            self.show_tool_pane = not self.show_tool_pane
            self.dirty = True
            return
        if action == "cycle_theme":
            self._cycle_theme()
            self.dirty = True
            return
        if action == "focus_next":
            self._focus_next(True)
            return
        if action == "clear_screen":
            self.chat = []
            self.chat_scroll = 0
            self.dirty = True
            return
        if name == "esc":
            if self.focus != "input":
                self.focus = "input"
            else:
                self._go("home")
            self.dirty = True
            return
        if self.focus == "input":
            self._input_key(name, ch, action)
        elif self.focus == "chat":
            if name == "up":
                self.chat_scroll += 1
                self.dirty = True
            elif name == "down":
                self.chat_scroll = max(0, self.chat_scroll - 1)
                self.dirty = True
        elif self.focus == "sidebar":
            if name == "down" and self.sidebar_index < len(self.files) - 1:
                self.sidebar_index += 1
                self._ensure_sidebar_visible()
                self.dirty = True
            elif name == "up" and self.sidebar_index > 0:
                self.sidebar_index -= 1
                self._ensure_sidebar_visible()
                self.dirty = True
            elif name in ("enter", "right"):
                self._preview_sidebar_file()
        elif self.focus == "toolpane":
            if name == "up":
                self.tool_scroll += 1
                self.dirty = True
            elif name == "down":
                self.tool_scroll = max(0, self.tool_scroll - 1)
                self.dirty = True

    def _ensure_sidebar_visible(self) -> None:
        region = self.regions.get("sidebar")
        if not region:
            return
        visible = max(1, region[3] - 2)
        if self.sidebar_index < self.sidebar_scroll:
            self.sidebar_scroll = self.sidebar_index
        elif self.sidebar_index >= self.sidebar_scroll + visible:
            self.sidebar_scroll = self.sidebar_index - visible + 1

    def _preview_sidebar_file(self) -> None:
        if not (0 <= self.sidebar_index < len(self.files)):
            return
        path = self.files[self.sidebar_index]
        self.focus = "toolpane"
        self.show_tool_pane = True
        try:
            if path.is_dir():
                self.tool_text = execute_tool(self.agent.tool_ctx, "list_dir",
                                              {"path": relative(self.root, path)})
            else:
                self.tool_text = execute_tool(self.agent.tool_ctx, "read_file",
                                              {"path": relative(self.root, path), "start": 1, "end": 200})
        except ValueError as exc:
            self.tool_text = f"error: {exc}"
        self.tool_scroll = 0
        self.dirty = True

    # ------------------------------------------------------ page handlers
    def _handle_providers_key(self, name: str, ch: str | None) -> None:
        items = self._provider_items()
        if name == "esc":
            self._back()
        elif name == "down":
            self.provider_index = min(len(items) - 1, self.provider_index + 1) if items else 0
        elif name == "up":
            self.provider_index = max(0, self.provider_index - 1)
        elif name == "enter" and items:
            self._activate_provider(items[self.provider_index]["id"])
        elif ch == "a":
            self._open_provider_form()
        elif ch == "d" and items:
            self._delete_provider(items[self.provider_index]["id"])
        self.dirty = True

    def _handle_models_key(self, name: str, ch: str | None) -> None:
        items = self._model_items()
        if name == "esc":
            self._back()
        elif name == "down":
            self.model_index = min(len(items) - 1, self.model_index + 1) if items else 0
        elif name == "up":
            self.model_index = max(0, self.model_index - 1)
        elif name == "enter" and items:
            self._set_model(items[self.model_index])
        elif ch == "a":
            self._open_add_model_form()
        self.dirty = True

    def _handle_themes_key(self, name: str, ch: str | None) -> None:
        names = available_theme_names(self.cfg.theme_dirs())
        if name == "esc":
            self._back()
        elif name == "down":
            self.theme_index = min(len(names) - 1, self.theme_index + 1) if names else 0
        elif name == "up":
            self.theme_index = max(0, self.theme_index - 1)
        elif name == "enter" and names:
            self._set_theme(names[self.theme_index])
        self.dirty = True

    def _settings_rows(self) -> list[tuple[str, str, str]]:
        """(key, label, current value) for the settings page."""
        defn = get_provider_def(self.cfg, str(self.cfg.get("provider", "openai"))) or {}
        return [
            ("provider", "Provider", defn.get("label", str(self.cfg.get("provider", "openai")))),
            ("model", "Model", getattr(self.provider, "model", "")),
            ("agent", "Agent", self.agent.agent_mode),
            ("theme", "Theme", self.theme.name),
            ("permission", "Permission", str(self.cfg.get("permission", "confirm"))),
            ("banner", "Banner", str(self.cfg.get("banner", "auto"))),
            ("temperature", "Temperature", str(self.cfg.get_path("agent.temperature", 0.2))),
            ("editor", "Editor", str(self.cfg.get("editor", "vi"))),
            ("layout", "Layout", str(self.cfg.get("layout", "chat"))),
        ]

    def _handle_settings_key(self, name: str, ch: str | None) -> None:
        rows = self._settings_rows()
        if name == "esc":
            self._back()
        elif name == "down":
            self.settings_index = min(len(rows) - 1, self.settings_index + 1)
        elif name == "up":
            self.settings_index = max(0, self.settings_index - 1)
        elif name == "enter" and rows:
            key = rows[self.settings_index][0]
            if key == "provider":
                self.provider_index = 0
                self._go("providers")
            elif key == "model":
                self.model_index = 0
                self._go("models")
            elif key == "theme":
                self.theme_index = 0
                self._go("themes")
            elif key == "agent":
                self._cycle_agent()
            elif key == "permission":
                order = ["confirm", "yolo", "strict"]
                current = order.index(str(self.cfg.get("permission", "confirm"))) \
                    if str(self.cfg.get("permission", "confirm")) in order else 0
                nxt = order[(current + 1) % len(order)]
                self.cfg["permission"] = nxt
                save_user_patch({"permission": nxt})
                self._append_chat({"kind": "system", "text": f"permission: {nxt}"})
            elif key == "banner":
                order = ["auto", "off"]
                nxt = "off" if str(self.cfg.get("banner", "auto")) == "auto" else "auto"
                self.cfg["banner"] = nxt
                save_user_patch({"banner": nxt})
            elif key == "layout":
                self._cycle_layout()
            elif key == "temperature":
                self._open_setting_form("temperature", "Temperature",
                                        str(self.cfg.get_path("agent.temperature", 0.2)))
            elif key == "editor":
                self._open_setting_form("editor", "Editor", str(self.cfg.get("editor", "vi")))
        self.dirty = True

    def _handle_sessions_key(self, name: str, ch: str | None) -> None:
        sessions = list_sessions(self.cfg)
        if name == "esc":
            self._back()
        elif name == "down":
            self.session_index = min(len(sessions) - 1, self.session_index + 1) if sessions else 0
        elif name == "up":
            self.session_index = max(0, self.session_index - 1)
        elif name == "enter" and sessions:
            self._resume_session(sessions[self.session_index]["id"])
        elif ch == "n":
            self._new_session()
            self._go("chat")
        elif ch == "d" and sessions:
            self._delete_session(sessions[self.session_index]["id"])
            self.session_index = max(0, min(self.session_index, len(list_sessions(self.cfg)) - 1))
        self.dirty = True

    def _handle_form_key(self, name: str, ch: str | None) -> None:
        form = self.form
        if not form or not form["fields"]:
            self.overlay, self.form = None, None
            self.dirty = True
            return
        fields = form["fields"]
        current_key = fields[form["index"]][0]
        if name == "esc":
            self.overlay, self.form = None, None
            self.dirty = True
            return
        if name == "enter" or name == "tab" or name == "down":
            if form["index"] < len(fields) - 1:
                form["index"] += 1
            elif name == "enter":
                self._save_form()
            self.dirty = True
            return
        if name == "up":
            form["index"] = max(0, form["index"] - 1)
            self.dirty = True
            return
        if name == "backspace":
            value = str(form["values"].get(current_key, fields[form["index"]][2]))
            form["values"][current_key] = value[:-1]
            self.dirty = True
            return
        if current_key == "type" and (name in ("left", "right") or ch == " "):
            form["values"]["type"] = "anthropic" if form["values"].get("type", "openai") == "openai" else "openai"
            self.dirty = True
            return
        if ch and len(ch) == 1:
            value = str(form["values"].get(current_key, fields[form["index"]][2]))
            form["values"][current_key] = value + ch
            self.dirty = True

    # ---------------------------------------------------------- palette
    def _palette_items(self) -> list[tuple[str, object]]:
        return [
            ("New chat", lambda: (self._new_session(), self._go("chat"))),
            ("Connect / switch provider", lambda: self._go("providers")),
            ("Switch model", lambda: self._go("models")),
            ("Add custom provider", self._open_provider_form),
            ("Settings", lambda: self._go("settings")),
            ("Sessions", lambda: self._go("sessions")),
            ("Themes", lambda: self._go("themes")),
            ("Edit AGENTS.md", self._edit_agents_file),
            ("View AGENTS.md", lambda: self._run_slash("/agents")),
            ("Cycle agent (Build/Plan)", self._cycle_agent),
            ("Compact session", self._compact),
            ("Undo last edit", lambda: self._run_slash("/undo")),
            ("Show git diff", lambda: self._run_slash("/diff")),
            ("Status", lambda: self._run_slash("/status")),
            ("Help", lambda: self._go("help")),
            ("Home", lambda: self._go("home")),
            ("Quit", lambda: setattr(self, "running", False)),
        ]

    def _handle_palette_key(self, name: str, ch: str | None) -> None:
        items = [item for item in self._palette_items()
                 if self.palette_query.lower() in item[0].lower()]
        if name == "esc":
            self.overlay = None
        elif name == "enter" and items:
            self.overlay = None
            items[min(self.palette_index, len(items) - 1)][1]()
        elif name == "down":
            self.palette_index = min(len(items) - 1, self.palette_index + 1) if items else 0
        elif name == "up":
            self.palette_index = max(0, self.palette_index - 1)
        elif name == "backspace":
            self.palette_query = self.palette_query[:-1]
            self.palette_index = 0
        elif ch and len(ch) == 1 and not ch.isspace():
            self.palette_query += ch
            self.palette_index = 0
        self.dirty = True

    # ------------------------------------------------------------ mouse
    def handle_mouse(self, ev: dict) -> None:
        x, y = ev["x"] - 1, ev["y"] - 1  # 0-based
        kind = ev["kind"]
        if kind in ("wheel_up", "wheel_down"):
            delta = 3 if kind == "wheel_up" else -3
            if self._in_region("chat", x, y):
                self.focus = "chat"
                self.chat_scroll = max(0, self.chat_scroll + (3 if kind == "wheel_up" else -3))
            elif self._in_region("sidebar", x, y):
                self.focus = "sidebar"
                self.sidebar_scroll = max(0, self.sidebar_scroll + (3 if kind == "wheel_up" else -3))
            elif self._in_region("toolpane", x, y):
                self.focus = "toolpane"
                self.tool_scroll = max(0, self.tool_scroll + (3 if kind == "wheel_up" else -3))
            self.dirty = True
            return
        if kind == "press" and ev["button"] == 0:
            if self.screen == "home":
                for zx, zy, zw, zh, action in self.home_zones:
                    if zx <= x < zx + zw and zy <= y < zy + zh:
                        self._run_slash(action)
                        self.dirty = True
                        return
                if self._in_region("input", x, y):
                    self.focus = "input"
                    self.dirty = True
                return
            for zx, zy, zw, zh, action in self.click_zones:
                if zx <= x < zx + zw and zy <= y < zy + zh:
                    if action == "home":
                        self._go("home")
                    elif action == "theme":
                        self._cycle_theme()
                    elif action == "help":
                        self._go("help")
                    elif action == "clear":
                        self._run_slash("/clear")
                    self.dirty = True
                    return
            sidebar = self.regions.get("sidebar")
            if sidebar and x == sidebar[0] + sidebar[2] - 1 and 0 < y < self.height - 1:
                self._dragging_divider = True
                return
            if sidebar and self._in_region("sidebar", x, y):
                self.focus = "sidebar"
                row = y - sidebar[1] - 1
                idx = self.sidebar_scroll + row
                if 0 <= idx < len(self.files):
                    now = time.time()
                    is_double = (self._last_click and self._last_click[0] == idx
                                 and now - self._last_click[2] < 0.45)
                    self._last_click = (idx, x, now)
                    self.sidebar_index = idx
                    self._ensure_sidebar_visible()
                    if is_double:
                        self._preview_sidebar_file()
                self.dirty = True
                return
            if self._in_region("input", x, y):
                self.focus = "input"
            elif self._in_region("chat", x, y):
                self.focus = "chat"
            elif self._in_region("toolpane", x, y):
                self.focus = "toolpane"
            self.dirty = True
        elif kind == "drag" and self._dragging_divider:
            new_width = max(16, min(max(16, self.width - 24), x + 1))
            self.cfg["ui"]["sidebar_width"] = new_width
            self.dirty = True
        elif kind == "release":
            self._dragging_divider = False

    def _in_region(self, name: str, x: int, y: int) -> bool:
        region = self.regions.get(name)
        if not region:
            return False
        return region[0] <= x < region[0] + region[2] and region[1] <= y < region[1] + region[3]

    # ---------------------------------------------------------- layout
    def _layout(self) -> dict[str, tuple[int, int, int, int]]:
        w, h = self.width, self.height
        layout = self._effective_layout()
        cfg_height = int(self.cfg.get_path("ui.input_height", 3))
        inner_width = max(4, w - 4)
        wrapped = max(1, len(wrap_text(self.input_text or " ", inner_width, indent="  ")))
        input_h = max(cfg_height, min(wrapped + 2, max(3, h // 3)))
        status_h = 1 if self.cfg.get_path("ui.status_bar", True) else 0
        body_top = 1
        regions: dict[str, tuple[int, int, int, int]] = {
            "header": (0, 0, w, 1),
            "input": (0, h - status_h - input_h, w, input_h),
        }
        if status_h:
            regions["status"] = (0, h - 1, w, 1)
        body_h = max(1, h - body_top - input_h - status_h)
        show_tool = self.show_tool_pane and bool(self.tool_text)
        if layout == "sidebar" and self.show_sidebar and w >= 32:
            side_w = max(16, min(int(self.cfg.get_path("ui.sidebar_width", 28)), w - 24))
            regions["sidebar"] = (0, body_top, side_w, body_h)
            chat_x = side_w
            chat_w = w - side_w
        else:
            chat_x, chat_w = 0, w
        if layout == "split" and show_tool and w >= 60 and body_h >= 8:
            tool_w = max(24, w // 3)
            regions["toolpane"] = (w - tool_w, body_top, tool_w, body_h)
            chat_w = w - tool_w - (chat_x or 0)
        elif show_tool and layout in ("sidebar", "chat", "split") and body_h >= 14:
            tool_h = max(5, min(10, body_h // 3))
            regions["toolpane"] = (chat_x, h - status_h - input_h - tool_h, chat_w, tool_h)
            body_h -= tool_h
        regions["chat"] = (chat_x, body_top, chat_w, body_h)
        return regions

    # ---------------------------------------------------------- render
    def render(self) -> None:
        now = time.time()
        if self.prev_screen is not None and not self.dirty and not (self.busy and now - self._last_render > 0.08):
            return
        self._last_render = now
        self.dirty = False
        if self.screen == "home":
            screen = self._render_home_lines()
        elif self.screen == "chat":
            screen = self._render_chat_screen()
        else:
            screen = self._render_page_lines(self.screen)
        if self.overlay and self.overlay["type"] == "palette":
            self._paint_palette(screen)
        if self.overlay and self.overlay["type"] == "form":
            self._paint_form(screen)
        if self.confirm:
            self._paint_confirm(screen)
        if self.prev_screen is None or len(self.prev_screen) != self.height:
            out = ["\x1b[H\x1b[2J"]
        else:
            out = []
        for i, line in enumerate(screen):
            if self.prev_screen is None or len(self.prev_screen) != self.height or self.prev_screen[i] != line:
                out.append(f"\x1b[{i + 1};1H{line}\x1b[K")
        self.prev_screen = screen
        if self._cursor_xy and self.focus == "input" and not self.overlay and not self.confirm \
                and self.screen in ("home", "chat"):
            out.append(f"\x1b[{self._cursor_xy[1] + 1};{self._cursor_xy[0] + 1}H")
            out.append(SHOW_CURSOR)
        else:
            out.append(HIDE_CURSOR)
        try:
            sys.stdout.write("".join(out))
            sys.stdout.flush()
        except (BrokenPipeError, OSError):
            self.running = False

    def _pad(self, text: str, width: int) -> str:
        missing = width - display_width(text)
        return text + (" " * missing if missing > 0 else "")

    def _render_chat_screen(self) -> list[str]:
        self.regions = self._layout()
        self.click_zones = []
        chat_lines = self._render_chat_lines()
        input_lines = self._render_input_lines()
        sidebar_lines = self._render_sidebar_lines() if "sidebar" in self.regions else []
        tool_lines = self._render_toolpane_lines() if "toolpane" in self.regions else []
        chat_h = self.regions["chat"][3]
        tool_is_right = bool(tool_lines) and self.regions["toolpane"][1] == self.regions["chat"][1]
        body_h = self.regions["sidebar"][3] if "sidebar" in self.regions else (
            chat_h + len(tool_lines) if tool_lines and not tool_is_right else chat_h)
        screen: list[str] = [self._render_chat_header()]
        for i in range(body_h):
            chat_line = chat_lines[i] if i < len(chat_lines) else self._pad("", self.regions["chat"][2])
            if tool_is_right:
                screen.append(chat_line + (tool_lines[i] if i < len(tool_lines) else ""))
            elif "sidebar" in self.regions:
                side_line = sidebar_lines[i] if i < len(sidebar_lines) else ""
                if tool_lines and i >= chat_h and i - chat_h < len(tool_lines):
                    screen.append(side_line + tool_lines[i - chat_h])
                else:
                    screen.append(side_line + chat_line)
            elif tool_lines and i >= chat_h and i - chat_h < len(tool_lines):
                screen.append(tool_lines[i - chat_h])
            else:
                screen.append(chat_line)
        screen.extend(input_lines)
        if "status" in self.regions:
            screen.append(self._render_status())
        return (screen + [""] * self.height)[: self.height]

    def _render_chat_header(self) -> str:
        w = self.regions.get("header", (0, 0, self.width, 1))[2]
        back = self.theme.paint("‹ home", "dim")
        title = self.theme.paint("  CODERO", "header", bold=True)
        agent_label = self.theme.paint(f"  {self.agent.agent_mode.capitalize()} agent", "primary", bold=True)
        model = self.theme.paint(f"  {getattr(self.provider, 'model', '?')}", "dim")
        left = back + title + agent_label + model
        self.click_zones = [(0, 0, display_width("‹ home"), 1, "home")]
        if w >= 56:
            right = self.theme.paint("  [help]", "dim")
            gap = max(1, w - display_width(left) - display_width("  [help]") - 1)
            return self._pad(left + " " * gap + right, w)
        return self._pad(left, w)

    def _render_status(self) -> str:
        region = self.regions.get("status", (0, 0, self.width, 1))
        w = region[2]
        cwd = Path(self.root).name or str(self.root)
        left = f" {cwd}  ·  {self.agent.agent_mode}  ·  {self.theme.name}  ·  {self.cfg.get('permission')}"
        if self.busy:
            frame = self.theme.spinner[int(time.time() * 12) % len(self.theme.spinner)] if self.theme.spinner else "…"
            middle = self.theme.paint(f"{frame} working…", "warning", bold=True)
        else:
            middle = self.theme.paint("ready", "success")
        right = f"shift+tab agent  ·  ctrl+p commands  ·  turns {self.agent.turns} "
        gap = max(1, w - display_width(left) - display_width(middle) - display_width(right))
        return self._pad(self.theme.paint(left, "dim") + " " * gap + middle + self.theme.paint(right, "dim"), w)

    def _render_sidebar_lines(self) -> list[str]:
        x, y, w, h = self.regions["sidebar"]
        chars = self.theme.border_chars()
        lines: list[str] = []
        lines.append(self.theme.paint(chars["tl"] + chars["h"] * (w - 2) + chars["tr"], "border"))
        inner_w = max(1, w - 2)
        visible = max(1, h - 2)
        self._ensure_sidebar_visible()
        for offset in range(visible):
            idx = self.sidebar_scroll + offset
            if idx >= len(self.files):
                lines.append(self.theme.paint(chars["v"] + " " * inner_w + chars["v"], "border"))
                continue
            path = self.files[idx]
            depth = len(path.relative_to(self.root).parts) - 1
            symbol = self.theme.symbols["dir"] if path.is_dir() else self.theme.symbols["file"]
            label = f"{'  ' * max(0, depth)}{symbol} {path.name}{'/' if path.is_dir() else ''}"
            painted = self.theme.paint(self._pad(label, inner_w), "fg",
                                       bold=idx == self.sidebar_index,
                                       bg="selected_bg" if idx == self.sidebar_index else None)
            lines.append(self.theme.paint(chars["v"], "border") + painted + self.theme.paint(chars["v"], "border"))
        lines.append(self.theme.paint(chars["bl"] + chars["h"] * (w - 2) + chars["br"], "border"))
        return lines

    def _render_chat_lines(self) -> list[str]:
        _, _, w, h = self.regions["chat"]
        display: list[str] = []
        inner = max(8, w - 1)
        for entry in self.chat:
            if entry["kind"] == "user":
                display.append(self.theme.paint(f"{self.theme.symbols['user']} you", "user", bold=True))
                for line in wrap_text(entry["text"], inner, indent="  "):
                    display.append(self.theme.paint(line, "fg"))
                display.append("")
            elif entry["kind"] == "assistant":
                display.append(self.theme.paint(f"{self.theme.symbols['assistant']} codero", "assistant", bold=True))
                for line in wrap_text(entry["text"], inner, indent="  "):
                    display.append(self.theme.paint(line, "fg"))
                display.append("")
            elif entry["kind"] == "tool":
                args = json.dumps(entry.get("arguments", {}))
                display.append(self.theme.paint(f"{self.theme.symbols['tool']} {entry['name']}({truncate(args, max(10, inner - 30))})", "tool"))
                if entry.get("result") and entry["result"] != "…":
                    for line in wrap_text(entry["result"], inner, indent="   ")[:5]:
                        display.append(self.theme.paint(line, "dim"))
                    if len(wrap_text(entry["result"], inner, indent="   ")) > 5:
                        display.append(self.theme.paint("   … (full output: ctrl+b tool pane)", "dim"))
                display.append("")
            elif entry["kind"] == "error":
                display.append(self.theme.paint(f"{self.theme.symbols['err']} {entry['text']}", "error"))
                display.append("")
            else:
                for line in wrap_text(entry["text"], inner, indent="  "):
                    display.append(self.theme.paint(line, "dim"))
                display.append("")
        if self.busy and not self.streaming:
            frame = self.theme.spinner[int(time.time() * 12) % len(self.theme.spinner)] if self.theme.spinner else "…"
            display.append(self.theme.paint(f"{frame} thinking…", "warning"))
        total = len(display)
        start = max(0, total - h - self.chat_scroll) if total > h else 0
        window = display[start:start + h]
        window += [""] * max(0, h - len(window))
        return [self._pad(line, w) for line in window]

    def _render_toolpane_lines(self) -> list[str]:
        x, y, w, h = self.regions["toolpane"]
        chars = self.theme.border_chars()
        lines = [self.theme.paint(chars["tl"] + chars["h"] * (w - 2) + chars["tr"], "border")]
        inner_w = max(1, w - 2)
        wrapped = wrap_text(self.tool_text or "(no tool output yet)", inner_w, indent=" ")
        start = max(0, min(self.tool_scroll, max(0, len(wrapped) - max(1, h - 2))))
        for line in wrapped[start:start + max(1, h - 2)]:
            lines.append(self.theme.paint(chars["v"], "border") + self._pad(line, inner_w)
                         + self.theme.paint(chars["v"], "border"))
        while len(lines) < h - 1:
            lines.append(self.theme.paint(chars["v"], "border") + " " * inner_w
                         + self.theme.paint(chars["v"], "border"))
        lines.append(self.theme.paint(chars["bl"] + chars["h"] * (w - 2) + chars["br"], "border"))
        return lines

    def _render_input_lines(self) -> list[str]:
        x, y, w, h = self.regions["input"]
        chars = self.theme.border_chars()
        inner_w = max(4, w - 2)
        prompt = self.theme.symbols["prompt"]
        text = self.input_text or ""
        visual: list[tuple[str, int]] = []
        current, start = "", 0
        if text:
            for i, ch in enumerate(text):
                if ch == "\n" or display_width(current) >= inner_w - (2 if not visual else 1):
                    visual.append((current, start))
                    current, start = "", i
                current += ch
            visual.append((current, start))
        else:
            visual.append(("", 0))
        if len(visual) > max(1, h - 2):
            visual = visual[-(h - 2):]
        self._cursor_xy = (x + 2, y + 1)
        for vi, (line, line_start) in enumerate(visual):
            if line_start <= self.input_cursor < line_start + len(line) or (
                    vi == len(visual) - 1 and self.input_cursor >= line_start + len(line)):
                self._cursor_xy = (x + 2 + (self.input_cursor - line_start), y + 1 + vi)
        rows: list[str] = [self.theme.paint(chars["tl"] + chars["h"] * (w - 2) + chars["tr"], "border")]
        for vi, (line, _start) in enumerate(visual):
            prefix = f"{prompt} " if vi == 0 else "  "
            if not text and vi == 0 and self.input_placeholder:
                content = self.theme.paint(prefix, "primary", bold=True) + \
                    self.theme.paint(self.input_placeholder, "dim", italic=True)
            else:
                content = self.theme.paint(prefix, "primary", bold=True) + line
            rows.append(self.theme.paint(chars["v"], "border") + self._pad(content, inner_w)
                        + self.theme.paint(chars["v"], "border"))
        while len(rows) < h - 1:
            rows.append(self.theme.paint(chars["v"], "border") + self.theme.paint(" " * inner_w, "fg")
                        + self.theme.paint(chars["v"], "border"))
        rows.append(self.theme.paint(chars["bl"] + chars["h"] * (w - 2) + chars["br"], "border"))
        return rows

    # ------------------------------------------------------------- home
    def _home_commands(self) -> list[tuple[str, str, str, str]]:
        """(command, description, key hint, slash action) — opencode style."""
        return [
            ("/help", "show help", "ctrl+h", "/help"),
            ("/editor", "open editor AGENTS.md", "ctrl+e", "/editor"),
            ("/init", "create/update AGENTS.md", "ctrl+i", "/init"),
            ("/models", "list models", "ctrl+m", "/models"),
            ("/providers", "connect a provider", "ctrl+o", "/providers"),
            ("/sessions", "list sessions", "ctrl+l", "/sessions"),
            ("/compact", "compact the session", "ctrl+c", "/compact"),
            ("/settings", "open settings", "ctrl+,", "/settings"),
            ("/new", "start a new chat", "enter", "/new"),
        ]

    def _render_home_lines(self) -> list[str]:
        w, h = self.width, self.height
        self.home_zones = []
        self.regions = {"input": (0, max(2, h - 5), w, 3)}
        rows: list[str] = [""] * h
        art = banner_mod.get_banner(w, str(self.cfg.get("banner", "auto")))
        if not art:
            art = ["CODERO"]
        # Centre the banner, then the command list, like opencode's splash.
        # Budget: art + version + gap + commands + input(3) + info + footer.
        needed = len(art) + 2 + len(self._home_commands()) + 5
        top = max(0, (h - needed) // 2)
        for i, line in enumerate(art):
            pad_left = max(0, (w - display_width(line)) // 2)
            rows[top + i] = " " * pad_left + self.theme.paint(line, "banner", bold=True)
        rows[top + len(art)] = self._pad(
            " " * max(0, (w - display_width(f"v{__version__}")) // 2) + f"v{__version__}", w)
        cmd_y = top + len(art) + 2
        for j, (command, description, hint, action) in enumerate(self._home_commands()):
            if cmd_y + j >= h - 5:
                break
            left = f"  {command:<12} {description}"
            line = self.theme.paint(left, "primary" if j % 2 == 0 else "fg")
            if w >= 50:
                line += self.theme.paint(f"{hint:>10}", "dim")
            rows[cmd_y + j] = self._pad(line, w)
            self.home_zones.append((0, cmd_y + j, w, 1, action))
        # Input box.
        input_lines = self._render_input_lines()
        for i, line in enumerate(input_lines):
            if self.regions["input"][1] + i < h:
                rows[self.regions["input"][1] + i] = line
        # Under the input box: agent · model · provider (opencode style).
        defn = get_provider_def(self.cfg, str(self.cfg.get("provider", "openai"))) or {}
        info = f"  {self.agent.agent_mode.capitalize()}  ·  {getattr(self.provider, 'model', '?')}  ·  {defn.get('label', self.cfg.get('provider', ''))}  ·  {self.cfg.get('permission')}"
        rows[h - 2] = self._pad(info, w)
        footer_left = "  enter send"
        footer_right = "shift+tab agents   ctrl+p commands  "
        gap = max(1, w - display_width(footer_left) - display_width(footer_right))
        rows[h - 1] = self._pad(
            self.theme.paint(footer_left, "dim") + " " * gap + self.theme.paint(footer_right, "dim"), w)
        return [self._pad(row, w) for row in rows]

    # -------------------------------------------------------------- pages
    def _page_frame(self, title: str, body: list[str], hint: str) -> list[str]:
        w, h = self.width, self.height
        rows: list[str] = []
        rows.append(self._pad(self.theme.paint(f"  {title}", "header", bold=True), w))
        rows.append(self.theme.paint("  " + "─" * max(1, w - 4), "border"))
        for line in body:
            rows.append(self._pad(line, w))
        while len(rows) < h - 1:
            rows.append(self._pad("", w))
        rows.append(self._pad(self.theme.paint(f"  {hint}", "dim"), w))
        return rows[:h]

    def _render_page_lines(self, screen: str) -> list[str]:
        if screen == "providers":
            items = self._provider_items()
            active = str(self.cfg.get("provider", ""))
            body = []
            for i, defn in enumerate(items[:18]):
                marker = "▸ " if i == self.provider_index else "  "
                key_mark = self.theme.paint("●", "success") if provider_has_key(self.cfg, defn["id"]) else self.theme.paint("○", "warning")
                custom = " (custom)" if defn["id"] in (self.cfg.get("providers") or {}) else ""
                active_mark = " *active*" if defn["id"] == active else ""
                body.append(f"  {marker}{key_mark} {defn.get('label', defn['id'])}{custom}{active_mark}")
                body.append(f"      {defn.get('base_url') or '(no URL)'}  ·  {defn.get('type', 'openai')}  ·  {defn.get('default_model', '')}")
            body += ["", "  ● = key set / local     ○ = no key yet (press 'a' or set an env var)"]
            return self._page_frame("Providers — connect / switch (no CLI needed)",
                                    body, "↑↓ navigate   enter connect   a add custom   d delete   esc back")
        if screen == "models":
            items = self._model_items()
            body = []
            for i, model in enumerate(items[:20]):
                marker = "▸ " if i == self.model_index else "  "
                current = " *current*" if model == getattr(self.provider, "model", "") else ""
                body.append(f"  {marker}{model}{current}")
            body += ["", f"  provider: {self.cfg.get('provider', '')} — any model name also works via /model <name>"]
            return self._page_frame("Models", body, "↑↓ navigate   enter use model   a add model   esc back")
        if screen == "themes":
            names = available_theme_names(self.cfg.theme_dirs())
            body = [f"  {'▸ ' if i == self.theme_index else '  '}{name}"
                    + (" *current*" if name == self.theme.name else "") for i, name in enumerate(names[:20])]
            return self._page_frame("Themes", body, "↑↓ navigate   enter apply   esc back")
        if screen == "settings":
            body = []
            for i, (key, label, value) in enumerate(self._settings_rows()):
                marker = "▸ " if i == self.settings_index else "  "
                body.append(f"  {marker}{label:<14} {value}")
            body += ["", "  Enter edits the highlighted setting. Providers, models and",
                     "  themes open their own pages; the rest cycle or prompt."]
            return self._page_frame("Settings", body, "↑↓ navigate   enter edit   esc back")
        if screen == "sessions":
            sessions = list_sessions(self.cfg)
            if not sessions:
                body = ["", "  No saved sessions yet.", "  Start a chat and it will appear here automatically."]
            else:
                body = []
                for i, s in enumerate(sessions[:20]):
                    marker = "▸ " if i == self.session_index else "  "
                    body.append(f"  {marker}{s['id']}  {s['saved_at']}  {s['messages']} messages")
            body += ["", "  Enter resumes a session. Sessions save automatically as you chat."]
            return self._page_frame("Chat sessions (local)", body, "↑↓ navigate   enter resume   n new   d delete   esc back")
        if screen == "help":
            return self._page_frame("Help", self._help_body(), "↑↓ scroll   esc back")
        return self._page_frame(screen, [], "esc back")

    def _help_body(self) -> list[str]:
        kb = self.cfg.get("keybindings", {})
        def keys(action: str) -> str:
            return ", ".join(kb.get(action, [])) or "—"
        lines = [
            "  Screens (separate pages — esc goes back)",
            "    Home      splash + input — type and press enter to chat",
            "    Chat      the conversation, with tool results inline",
            "    Providers connect / add custom providers (no CLI needed)",
            "    Models    pick a model for the active provider",
            "    Settings  provider, model, agent, theme, permission…",
            "    Sessions  resume or delete local chat sessions",
            "    Themes    pick a colour theme",
            "",
            "  Agents — shift+tab cycles: Build (full tools) ⇄ Plan (read-only)",
            "    Build edits files and runs commands; Plan only inspects and",
            "    produces a numbered plan. /agent build | /agent plan.",
            "",
            "  Keys",
            f"    {keys('submit'):24} submit message",
            f"    {keys('newline'):24} insert newline",
            f"    {keys('providers'):24} provider manager",
            f"    {keys('models'):24} model picker",
            f"    {keys('palette'):24} command palette",
            f"    {keys('cycle_agent'):24} cycle agent (Build / Plan)",
            f"    {keys('toggle_tool_pane'):24} tool output pane (in chat)",
            f"    {keys('quit'):24} interrupt / quit",
            "",
            "  Mouse / touch",
            "    tap a row on the home screen to open it",
            "    scroll wheel scrolls chat; drag the sidebar divider to resize",
            "",
            "  Slash commands",
            "    /help  /providers  /models  /settings  /sessions  /themes",
            "    /new  /compact  /agent  /editor  /init  /agents",
            "    /theme  /layout  /permission  /banner  /diff  /undo",
            "    /save  /load <id>  /status  /config  /quit",
            "",
            "  AGENTS.md is the project's instruction file — customize it",
            "  freely; Codero loads it into every conversation.",
            "  All keybindings are remappable in ~/.config/codero/config.json",
        ]
        start = max(0, self.help_scroll)
        return lines[start:start + max(4, self.height - 6)]

    # ---------------------------------------------------------- overlays
    def _overlay_box(self, screen: list[str], title: str, body: list[str], width: int) -> None:
        height = min(self.height - 2, len(body) + 3)
        x0 = max(1, (self.width - width) // 2)
        y0 = max(1, (self.height - height) // 2)
        chars = self.theme.border_chars()
        inner = max(1, width - 2)
        rows = [self.theme.paint(chars["tl"] + chars["h"] * inner + chars["tr"], "border")]
        rows.append(self.theme.paint(chars["v"], "border")
                    + self.theme.paint(" " + title, "header", bold=True, bg="selected_bg")
                    + " " * max(0, inner - display_width(title) - 1)
                    + self.theme.paint(chars["v"], "border"))
        for line in body[:height - 3]:
            rows.append(self.theme.paint(chars["v"], "border") + self._pad(line, inner)
                        + self.theme.paint(chars["v"], "border"))
        while len(rows) < height - 1:
            rows.append(self.theme.paint(chars["v"], "border") + " " * inner + self.theme.paint(chars["v"], "border"))
        rows.append(self.theme.paint(chars["bl"] + chars["h"] * inner + chars["br"], "border"))
        for i, row in enumerate(rows):
            if y0 + i < self.height:
                screen[y0 + i] = " " * x0 + row

    def _paint_palette(self, screen: list[str]) -> None:
        items = [item for item in self._palette_items()
                 if self.palette_query.lower() in item[0].lower()]
        body = [f"  > {self.palette_query}"] + [
            f"  {'▸ ' if i == self.palette_index else '  '}{label}" for i, (label, _) in enumerate(items[:14])
        ] or ["  (no matches)"]
        self._overlay_box(screen, " Command palette ", body, min(48, self.width - 4))

    def _paint_form(self, screen: list[str]) -> None:
        form = self.form or {}
        body = []
        for i, (key, label, default) in enumerate(form.get("fields", [])):
            value = str(form.get("values", {}).get(key, default))
            marker = "▸ " if i == form.get("index", 0) else "  "
            body.append(f"  {marker}{label}: {value if value else '(empty)'}")
        body += ["", "  Tab/Enter: next field · Enter on last: save · Esc: cancel",
                 "  (type field: ←/→ or space toggles openai / anthropic)"]
        self._overlay_box(screen, form.get("title", " Form "), body, min(68, self.width - 4))

    def _paint_confirm(self, screen: list[str]) -> None:
        if not self.confirm:
            return
        preview = json.dumps(self.confirm.arguments)[:200]
        body = [
            f"  {self.theme.paint(self.confirm.name, 'tool', bold=True)}",
            f"  {preview}",
            "",
            "  [y] allow once    [n] deny    (Ctrl+C also denies)",
        ]
        self._overlay_box(screen, " Confirm tool call ", body, min(60, self.width - 4))

    # --------------------------------------------------------- terminal
    def _enter(self) -> None:
        if self._fd is None:
            return
        try:
            import termios
            self._old_termios = termios.tcgetattr(self._fd)
            attrs = termios.tcgetattr(self._fd)
            attrs[0] &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK | termios.ISTRIP
                          | termios.INLCR | termios.IGNCR | termios.ICRNL | termios.IXON)
            attrs[1] &= ~termios.OPOST
            attrs[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN)
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 1
            termios.tcsetattr(self._fd, termios.TCSADRAIN, attrs)
        except Exception:
            self._old_termios = None
        if self.cfg.get_path("ui.mouse", True):
            sys.stdout.write(MOUSE_ON)
        sys.stdout.write(ALT_ON + PASTE_ON + HIDE_CURSOR)
        sys.stdout.flush()

        def on_winch(_signum, _frame):
            self.resized = True
            self.dirty = True

        try:
            signal.signal(signal.SIGWINCH, on_winch)
        except (ValueError, OSError):
            pass

    def _exit(self) -> None:
        if self.cfg.get_path("ui.mouse", True):
            sys.stdout.write(MOUSE_OFF)
        sys.stdout.write(PASTE_OFF + SHOW_CURSOR + ALT_OFF)
        sys.stdout.flush()
        if self._old_termios is not None and self._fd is not None:
            try:
                import termios
                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old_termios)
            except Exception:
                pass
        self._autosave()
        print(f"\nCodero — {self.agent.turns} turn(s), "
              f"{self.agent.total_usage['input'] + self.agent.total_usage['output']} tokens. Session: {self.session_id}")

    def run(self) -> None:
        if self._fd is None:
            print("Codero needs a TTY. Use `codero --print \"prompt\"` for non-interactive mode.", file=sys.stderr)
            return
        self._enter()
        try:
            while self.running:
                while True:
                    try:
                        self.handle_event(self.events.get_nowait())
                    except queue.Empty:
                        break
                if self.resized:
                    self.resized = False
                    self.width, self.height = shutil.get_terminal_size((80, 24))
                    self.prev_screen = None
                    self.dirty = True
                if self._fd is not None and select.select([self._fd], [], [], 0.05)[0]:
                    try:
                        data = os.read(self._fd, 4096)
                    except OSError:
                        data = b""
                    if data:
                        for event in self.parser.feed(data):
                            if event[0] == "key":
                                self.handle_key(event[1])
                            elif event[0] == "char":
                                self.handle_key("", event[1])
                            elif event[0] == "paste":
                                for ch in event[1]:
                                    if ch == "\n":
                                        self._insert_char("\n")
                                    elif ch != "\r":
                                        self._insert_char(ch)
                                self.dirty = True
                            elif event[0] == "mouse":
                                self.handle_mouse(event[1])
                self.render()
        finally:
            self._exit()
