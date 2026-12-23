"""The agent loop: chat → tools → chat, with permissions and undo.

The agent runs in a worker thread. It talks to the UI only through
``on_event`` callbacks and a ``confirm_fn`` — so the same loop powers the
TUI, ``--print`` mode and tests.
"""
from __future__ import annotations

import subprocess
import threading
from pathlib import Path

from .tools import READ_TOOLS, ToolContext, execute_tool, get_tool_schemas
from .utils import list_project_files, truncate

SYSTEM_TEMPLATE = """You are Codero, a terminal AI coding agent. You work in a local project
directory and you have tools to read, write, edit, search and run commands.

Rules:
- Always read a file before editing it. Prefer edit_file for small changes;
  use write_file only for new files or full rewrites.
- Never invent file contents, paths or APIs. Verify with tools first.
- After changing code, run the project's tests or build when one is obvious.
- Keep answers short and concrete. Mention files you changed by name.
- If a request is ambiguous and risky, ask one clarifying question instead
  of guessing destructively.
- Do not run destructive commands (rm -rf, git reset --hard, force push).

Project context:
{context}"""

INIT_TEMPLATE = """# CODERO.md — project instructions for the Codero agent

## Project
<!-- What this project is, how to build/run/test it. -->

## Conventions
<!-- Coding style, naming, things to avoid. -->

## Notes
<!-- Anything the agent should always remember. -->
"""


def _git_context(root: Path) -> str:
    try:
        branch = subprocess.run(["git", "-C", str(root), "branch", "--show-current"],
                                capture_output=True, text=True, timeout=5)
        status = subprocess.run(["git", "-C", str(root), "status", "--short"],
                                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if branch.returncode != 0:
        return ""
    lines = [f"git branch: {branch.stdout.strip() or '(detached)'}"]
    if status.stdout.strip():
        lines.append("uncommitted changes:\n" + status.stdout.strip()[:1500])
    return "\n".join(lines)


def build_context(root: Path) -> str:
    parts = [f"working directory: {root}"]
    git = _git_context(root)
    if git:
        parts.append(git)
    files = list_project_files(root, max_files=60, max_depth=2)
    if files:
        names = []
        for path in files:
            try:
                names.append(str(path.relative_to(root)) + ("/" if path.is_dir() else ""))
            except ValueError:
                pass
        parts.append("top-level tree:\n" + "\n".join(names[:60]))
    instructions = root / "CODERO.md"
    if instructions.is_file():
        parts.append("CODERO.md:\n" + instructions.read_text(encoding="utf-8", errors="replace")[:4000])
    return "\n\n".join(parts)


class Agent:
    def __init__(self, root: Path, cfg, provider, confirm_fn=None, on_event=None):
        self.root = Path(root)
        self.cfg = cfg
        self.provider = provider
        self.confirm_fn = confirm_fn
        self.on_event = on_event
        self.history: list[dict] = [
            {"role": "system", "content": SYSTEM_TEMPLATE.format(context=build_context(self.root))},
        ]
        self.tool_ctx = ToolContext(
            root=self.root,
            max_output_chars=int(cfg.get_path("agent.tool_output_chars", 12_000)),
            command_timeout=int(cfg.get_path("agent.command_timeout", 60)),
        )
        self.interrupt = threading.Event()
        self.total_usage: dict[str, int] = {"input": 0, "output": 0}
        self.turns = 0

    # -- helpers ---------------------------------------------------------
    def emit(self, event: dict) -> None:
        if self.on_event:
            self.on_event(event)

    def reset_interrupt(self) -> None:
        self.interrupt.clear()

    def trim_history(self) -> None:
        """Drop oldest user turns (never orphaning a tool result) if over budget."""
        limit = int(self.cfg.get_path("agent.context_chars", 120_000))
        while len(self.history) > 3 and sum(len(str(m.get("content", ""))) for m in self.history) > limit:
            # Find the next user message after the system prompt.
            drop = next((i for i in range(1, len(self.history)) if self.history[i]["role"] == "user"), None)
            if drop is None:
                break
            del self.history[drop]
            # If we orphaned tool results, drop them too.
            while len(self.history) > 1 and self.history[1]["role"] == "tool":
                del self.history[1]

    def _needs_confirm(self, tool_name: str) -> bool:
        mode = str(self.cfg.get("permission", "confirm")).lower()
        if mode == "yolo":
            return False
        if mode == "strict":
            return True
        return tool_name not in READ_TOOLS  # "confirm": writes and commands ask

    def undo(self) -> str:
        if not self.tool_ctx.undo_stack:
            return "nothing to undo"
        snapshot = self.tool_ctx.undo_stack.pop()
        path = Path(snapshot["path"])
        if snapshot["previous"] is None:
            if path.is_file():
                path.unlink()
            return f"undid creation of {path.name}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(snapshot["previous"], encoding="utf-8")
        return f"restored previous version of {path.name}"

    # -- main loop --------------------------------------------------------
    def run_turn(self, user_text: str) -> None:
        self.turns += 1
        self.history.append({"role": "user", "content": user_text})
        self.emit({"type": "turn_start", "text": user_text})
        max_steps = int(self.cfg.get_path("agent.max_steps", 12))
        for _step in range(max_steps):
            if self.interrupt.is_set():
                self.emit({"type": "error", "text": "Interrupted by user."})
                return
            self.trim_history()
            try:
                response = self.provider.chat(
                    self.history, get_tool_schemas(),
                    on_token=lambda chunk: self.emit({"type": "token", "text": chunk}),
                    temperature=float(self.cfg.get_path("agent.temperature", 0.2)),
                    max_tokens=int(self.cfg.get_path("agent.max_tokens", 4096)),
                )
            except Exception as exc:  # ProviderError or anything else
                self.emit({"type": "error", "text": f"provider error: {exc}"})
                return
            usage = response.usage or {}
            self.total_usage["input"] += int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            self.total_usage["output"] += int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
            self.history.append({
                "role": "assistant", "content": response.text,
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                    for tc in response.tool_calls
                ] if response.tool_calls else [],
            })
            if not response.tool_calls:
                if response.text:
                    self.emit({"type": "assistant_done", "text": response.text})
                else:
                    self.emit({"type": "assistant_done", "text": "(no text response)"})
                self.emit({"type": "turn_done"})
                return
            # Execute tools one by one, in order.
            for call in response.tool_calls:
                if self.interrupt.is_set():
                    self.emit({"type": "error", "text": "Interrupted by user."})
                    return
                self.emit({"type": "tool_call", "name": call.name, "arguments": call.arguments})
                allowed = True
                if self._needs_confirm(call.name):
                    allowed = bool(self.confirm_fn(call.name, call.arguments)) if self.confirm_fn else False
                if not allowed:
                    result = "denied by user"
                    self.emit({"type": "tool_denied", "name": call.name, "arguments": call.arguments})
                else:
                    result = execute_tool(self.tool_ctx, call.name, call.arguments)
                    self.emit({"type": "tool_result", "name": call.name,
                               "arguments": call.arguments, "result": result})
                self.history.append({
                    "role": "tool", "tool_call_id": call.id,
                    "content": truncate(result, 20_000),
                })
        self.emit({"type": "error",
                   "text": f"reached max_steps ({max_steps}) without a final answer."})
        self.emit({"type": "turn_done"})
