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
from .config import history_file, save_user_patch, user_config_path
from .session import list_sessions, load_session, new_session_id, save_session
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
        self.input_history: list[str] = []
        self._hist_index: int | None = None
        self._hist_draft = ""
        self._load_history()

        # panes
        self.focus = "input"
        self.show_sidebar = str(cfg.get("layout", "sidebar")) == "sidebar"
        self.show_tool_pane = bool(cfg.get_path("ui.tool_pane", True))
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
        self.overlay: dict | None = None  # {"type": "help"|"palette", ...}
        self.confirm: ConfirmRequest | None = None
        self.help_scroll = 0
        self.palette_query = ""
        self.palette_index = 0

        agent.on_event = self.events.put
        self._refresh_files()
        self._refresh_banner()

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

    def _refresh_banner(self) -> None:
        lines = banner_mod.get_banner(self.width, str(self.cfg.get("banner", "auto")))
        if lines:
            self.chat.insert(0, {"kind": "banner", "lines": lines})
        else:
            self.chat = [e for e in self.chat if e["kind"] != "banner"]

    def _is_configured(self) -> bool:
        if type(self.provider).__name__ == "MockProvider":
            return True
        base = str(self.cfg.get("base_url", "")).lower()
        if any(host in base for host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")):
            return True
        return bool(self.cfg.resolved_api_key())

    # ------------------------------------------------------------ chat
    def _append_chat(self, entry: dict) -> None:
        self.chat.append(entry)
        if len(self.chat) > 400:  # bound memory in long sessions
            self.chat = [e for e in self.chat if e["kind"] == "banner"] + \
                        [e for e in self.chat if e["kind"] != "banner"][-350:]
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
            self.show_tool_pane = True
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
            return
        self.input_history.append(text)
        self._save_history_line(text)
        if text.startswith("/"):
            self._run_slash(text)
            self.dirty = True
            return
        if self.busy:
            self._append_chat({"kind": "system", "text": "busy — wait for the current turn, or press Ctrl+C to interrupt"})
            self.dirty = True
            return
        if not self._is_configured():
            self._append_chat({
                "kind": "system",
                "text": "No API key configured. Set CODERO_API_KEY (or OPENAI_API_KEY), "
                        "or run a local model: `codero --provider ollama --model qwen2.5-coder:7b`, "
                        "or try the key-free demo: `codero --demo`.",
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
        elif cmd == "clear":
            self.chat = [e for e in self.chat if e["kind"] == "banner"]
            self.chat_scroll = 0
        elif cmd == "theme":
            if arg and arg in available_theme_names(self.cfg.theme_dirs()):
                self._set_theme(arg)
            else:
                self._cycle_theme()
        elif cmd == "layout":
            if arg:
                self.cfg["layout"] = arg
                save_user_patch({"layout": arg})
                self.show_sidebar = arg == "sidebar"
                self._append_chat({"kind": "system", "text": f"layout: {arg}"})
            else:
                self._cycle_layout()
        elif cmd == "model":
            if arg:
                self.provider.model = arg
                self.cfg["model"] = arg
                save_user_patch({"model": arg})
                self._append_chat({"kind": "system", "text": f"model: {arg}"})
            else:
                self._append_chat({"kind": "system", "text": f"model: {self.provider.model} ({type(self.provider).__name__})"})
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
                self._refresh_banner()
        elif cmd == "undo":
            self._append_chat({"kind": "system", "text": self.agent.undo()})
        elif cmd == "diff":
            result = execute_tool(self.agent.tool_ctx, "git_diff", {})
            self._append_chat({"kind": "system", "text": f"git diff --stat:\n{result}"})
        elif cmd == "files":
            self.show_sidebar = not self.show_sidebar
            self.cfg["layout"] = "sidebar" if self.show_sidebar else "chat"
            self._refresh_files()
        elif cmd == "tools":
            self._append_chat({"kind": "system",
                               "text": "tools: " + ", ".join(t.name for t in TOOLS)})
        elif cmd == "init":
            target = self.root / "CODERO.md"
            if target.is_file():
                self._append_chat({"kind": "system", "text": "CODERO.md already exists"})
            else:
                target.write_text(INIT_TEMPLATE)
                self._append_chat({"kind": "system", "text": "created CODERO.md — fill it in to teach the agent your project"})
        elif cmd == "new":
            self.agent.history = self.agent.history[:1]
            self.agent.turns = 0
            self.agent.tool_ctx.undo_stack.clear()
            self.session_id = new_session_id()
            self.chat = [e for e in self.chat if e["kind"] == "banner"]
            self._append_chat({"kind": "system", "text": "new session"})
        elif cmd == "save":
            path = save_session(self.cfg, self.agent.history,
                                {"id": self.session_id, "model": getattr(self.provider, "model", "")})
            self._append_chat({"kind": "system", "text": f"saved session {path}"})
        elif cmd == "load":
            if not arg:
                self._append_chat({"kind": "system", "text": "usage: /load <session-id-prefix>"})
            else:
                try:
                    data = load_session(self.cfg, arg)
                    self.agent.history = data["history"]
                    self.session_id = data["id"]
                    self.chat = [e for e in self.chat if e["kind"] == "banner"]
                    self._append_chat({"kind": "system", "text": f"loaded session {data['id']} ({len(data['history'])} messages)"})
                except (FileNotFoundError, OSError, KeyError, json.JSONDecodeError) as exc:
                    self._append_chat({"kind": "error", "text": f"load failed: {exc}"})
        elif cmd == "history":
            sessions = list_sessions(self.cfg)
            if not sessions:
                self._append_chat({"kind": "system", "text": "no saved sessions yet"})
            else:
                self._append_chat({"kind": "system",
                                   "text": "\n".join(f"{s['id']}  {s['saved_at']}  {s['messages']} messages" for s in sessions[:15])})
        elif cmd == "status":
            self._append_chat({"kind": "system", "text": self._status_text()})
        elif cmd == "config":
            self._append_chat({"kind": "system",
                               "text": f"user config: {user_config_path()}\n" + json.dumps(self.cfg, indent=1)[:3000]})
        elif cmd in ("help", "h", "?"):
            self.overlay = {"type": "help"}
        elif cmd == "version":
            self._append_chat({"kind": "system", "text": f"codero {__version__}"})
        else:
            self._append_chat({"kind": "error", "text": f"unknown command /{cmd} — try /help"})

    def _status_text(self) -> str:
        key = self.cfg.resolved_api_key()
        return (f"root: {self.root}\nprovider: {type(self.provider).__name__}  model: {getattr(self.provider, 'model', '?')}\n"
                f"api key: {'set' if key else 'not set'}  permission: {self.cfg.get('permission')}\n"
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

    def handle_key(self, name: str, ch: str | None = None) -> None:
        if self.overlay and self.overlay["type"] == "help":
            if name in ("esc", "enter", "f1") or ch in ("q", "?"):
                self.overlay = None
            elif name == "down":
                self.help_scroll += 1
            elif name == "up":
                self.help_scroll = max(0, self.help_scroll - 1)
            self.dirty = True
            return
        if self.overlay and self.overlay["type"] == "palette":
            self._handle_palette_key(name, ch)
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
        if action == "scroll_up":
            self.chat_scroll += max(1, self.height // 3)
            self.dirty = True
            return
        if action == "scroll_down":
            self.chat_scroll = max(0, self.chat_scroll - max(1, self.height // 3))
            self.dirty = True
            return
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
        if action == "palette":
            self.overlay = {"type": "palette"}
            self.palette_query, self.palette_index = "", 0
            self.dirty = True
            return
        if action == "help":
            self.overlay = {"type": "help"}
            self.help_scroll = 0
            self.dirty = True
            return
        if action == "focus_next":
            self._focus_next(True)
            return
        if action == "focus_prev":
            self._focus_next(False)
            return
        if action == "clear_screen":
            self.chat = [e for e in self.chat if e["kind"] == "banner"]
            self.chat_scroll = 0
            self.dirty = True
            return

        if self.focus == "input":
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

    # ---------------------------------------------------------- palette
    def _palette_items(self) -> list[tuple[str, object]]:
        return [
            ("Cycle theme", self._cycle_theme),
            ("Cycle layout", self._cycle_layout),
            ("Toggle sidebar", lambda: setattr(self, "show_sidebar", not self.show_sidebar)),
            ("Toggle tool pane", lambda: setattr(self, "show_tool_pane", not self.show_tool_pane)),
            ("New session", lambda: self._run_slash("/new")),
            ("Undo last edit", lambda: self._run_slash("/undo")),
            ("Show git diff", lambda: self._run_slash("/diff")),
            ("Status", lambda: self._run_slash("/status")),
            ("Help", lambda: setattr(self, "overlay", {"type": "help"})),
            ("Clear chat", lambda: self._run_slash("/clear")),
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
            for zx, zy, zw, zh, action in self.click_zones:
                if zx <= x < zx + zw and zy <= y < zy + zh:
                    if action == "theme":
                        self._cycle_theme()
                    elif action == "help":
                        self.overlay = {"type": "help"}
                    elif action == "clear":
                        self._run_slash("/clear")
                    self.dirty = True
                    return
            sidebar = self.regions.get("sidebar")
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
        # Grow the input box when the draft wraps.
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
        body_h = h - body_top - input_h - status_h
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
        self.regions = self._layout()
        self.click_zones = []
        chat_lines = self._render_chat_lines()
        input_lines = self._render_input_lines()
        sidebar_lines = self._render_sidebar_lines() if "sidebar" in self.regions else []
        tool_lines = self._render_toolpane_lines() if "toolpane" in self.regions else []
        chat_h = self.regions["chat"][3]
        # A tool pane is either docked on the right (same top as chat) or
        # below the chat (spanning the chat column only, sidebar continues).
        tool_is_right = bool(tool_lines) and self.regions["toolpane"][1] == self.regions["chat"][1]
        body_h = self.regions["sidebar"][3] if "sidebar" in self.regions else (
            chat_h + len(tool_lines) if tool_lines and not tool_is_right else chat_h)
        screen: list[str] = [self._render_header()]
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
        # Defensive: the screen must be exactly `height` rows.
        screen = (screen + [""] * self.height)[: self.height]
        if self.overlay:
            self._paint_overlay(screen)
        elif self.confirm:
            self._paint_confirm(screen)
        # Diff against previous frame: only rewrite changed rows.
        if self.prev_screen is None or len(self.prev_screen) != self.height:
            out = ["\x1b[H\x1b[2J"]
        else:
            out = []
        for i, line in enumerate(screen):
            if self.prev_screen is None or len(self.prev_screen) != self.height or self.prev_screen[i] != line:
                out.append(f"\x1b[{i + 1};1H{line}\x1b[K")
        self.prev_screen = screen
        if self._cursor_xy and self.focus == "input" and not self.overlay and not self.confirm:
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

    def _render_header(self) -> str:
        w = self.regions.get("header", (0, 0, self.width, 1))[2]
        left = self.theme.paint("❖ CODERO", "header", bold=True)
        left += self.theme.paint(f"  {getattr(self.provider, 'model', '?')}", "dim")
        if w >= 56:
            chips = []
            for label, action in (("theme", "theme"), ("help", "help"), ("clear", "clear")):
                chips.append((label, action))
            right_plain = "  ".join(f"[{label}]" for label, _ in chips)
            # Record clickable zones (right-aligned).
            cursor = w - display_width(right_plain)
            for label, action in chips:
                chip_w = display_width(f"[{label}]")
                self.click_zones.append((cursor, 0, chip_w, 1, action))
                cursor += chip_w + 2
            right = "  ".join(self.theme.paint(f"[{label}]", "dim") for label, _ in chips)
            gap = max(1, w - display_width(left) - display_width(right_plain) - 1)
            return self._pad(left + " " * gap + right, w)
        return self._pad(left, w)

    def _render_status(self) -> str:
        region = self.regions.get("status", (0, 0, self.width, 1))
        w = region[2]
        cwd = Path(self.root).name or str(self.root)
        left = f" {cwd}  ·  focus: {self.focus}  ·  {self.theme.name} / {self.cfg.get('layout')}  ·  {self.cfg.get('permission')}"
        if self.busy:
            frame = self.theme.spinner[int(time.time() * 12) % len(self.theme.spinner)] if self.theme.spinner else "…"
            middle = self.theme.paint(f"{frame} working…", "warning", bold=True)
        else:
            middle = self.theme.paint("ready", "success")
        right = f"turns {self.agent.turns}  tok {self.agent.total_usage['input']}+{self.agent.total_usage['output']} "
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
            if entry["kind"] == "banner":
                for line in entry.get("lines", []):
                    display.append(self.theme.paint(self._pad(line, inner), "banner", bold=True))
                display.append("")
            elif entry["kind"] == "user":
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
                        display.append(self.theme.paint("   … (full output in tool pane)", "dim"))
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
        # Wrap while remembering cursor position.
        visual: list[tuple[str, int]] = []  # (display line, char index at line start)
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
            content = self.theme.paint(prefix, "primary", bold=True) + line
            rows.append(self.theme.paint(chars["v"], "border") + self._pad(content, inner_w)
                        + self.theme.paint(chars["v"], "border"))
        while len(rows) < h - 1:
            rows.append(self.theme.paint(chars["v"], "border") + self.theme.paint(" " * inner_w, "fg")
                        + self.theme.paint(chars["v"], "border"))
        rows.append(self.theme.paint(chars["bl"] + chars["h"] * (w - 2) + chars["br"], "border"))
        return rows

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
            rows.append(self.theme.paint(chars["v"], "border")
                        + self._pad(line, inner, ) + self.theme.paint(chars["v"], "border"))
        while len(rows) < height - 1:
            rows.append(self.theme.paint(chars["v"], "border") + " " * inner + self.theme.paint(chars["v"], "border"))
        rows.append(self.theme.paint(chars["bl"] + chars["h"] * inner + chars["br"], "border"))
        for i, row in enumerate(rows):
            if y0 + i < self.height:
                screen[y0 + i] = " " * x0 + row

    def _paint_overlay(self, screen: list[str]) -> None:
        if self.overlay["type"] == "help":
            body = self._help_body()
            self._overlay_box(screen, " Codero — help (F1 / Esc to close) ", body,
                              min(72, self.width - 4))
        elif self.overlay["type"] == "palette":
            items = [item for item in self._palette_items()
                     if self.palette_query.lower() in item[0].lower()]
            body = [f"  > {self.palette_query}"] + [
                f"  {'▸ ' if i == self.palette_index else '  '}{label}" for i, (label, _) in enumerate(items[:12])
            ] or ["  (no matches)"]
            self._overlay_box(screen, " Command palette ", body, min(48, self.width - 4))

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

    def _help_body(self) -> list[str]:
        kb = self.cfg.get("keybindings", {})
        def keys(action: str) -> str:
            return ", ".join(kb.get(action, [])) or "—"
        lines = [
            "  Chat & input",
            f"    {keys('submit'):24} submit message",
            f"    {keys('newline'):24} insert newline",
            f"    {keys('history_prev'):24} previous message",
            f"    {keys('clear_input'):24} clear input",
            f"    {keys('delete_word'):24} delete word",
            "  Panes & views",
            f"    {keys('toggle_sidebar'):24} toggle file sidebar",
            f"    {keys('toggle_tool_pane'):24} toggle tool output pane",
            f"    {keys('focus_next'):24} cycle pane focus (Tab)",
            f"    {keys('scroll_up'):24} scroll chat",
            f"    {keys('palette'):24} command palette",
            f"    {keys('cycle_theme'):24} next theme",
            f"    {keys('help'):24} this help",
            f"    {keys('quit'):24} interrupt / quit",
            "",
            "  Mouse / touch",
            "    tap a file in the sidebar to select, double-tap to preview",
            "    scroll wheel scrolls chat, sidebar and tool pane",
            "    drag the sidebar divider to resize it",
            "    tap [theme] / [help] / [clear] in the header",
            "",
            "  Slash commands",
            "    /theme  /layout  /model  /permission  /banner",
            "    /new  /save  /load <id>  /history  /status",
            "    /diff  /undo  /init  /files  /tools  /config  /help  /quit",
            "",
            "  All of the above is remappable in ~/.config/codero/config.json",
        ]
        start = max(0, self.help_scroll)
        return lines[start:start + max(4, self.height - 8)]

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
                # Drain agent events.
                while True:
                    try:
                        self.handle_event(self.events.get_nowait())
                    except queue.Empty:
                        break
                if self.resized:
                    self.resized = False
                    self.width, self.height = shutil.get_terminal_size((80, 24))
                    self.prev_screen = None
                    self._refresh_banner()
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
