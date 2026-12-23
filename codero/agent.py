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

AGENTS_TEMPLATE = """# AGENTS.md — instructions for the Codero AI coding agent

Codero reads this file on every run. Customize it freely: anything here
shapes how the agent works in this project.

## Project overview
<!-- What this project is, what it does, who it is for. -->

## Build, run and test
<!-- Exact commands. The agent runs these after making changes.
     e.g. build: `make build`   test: `python3 -m unittest discover -s tests` -->

## Architecture
<!-- Key directories, entry points, patterns used in the codebase. -->

## Conventions
<!-- Coding style, naming, error handling, things to always / never do. -->

## Do not
<!-- Forbidden actions, e.g. "never edit vendor/", "no new dependencies". -->

## Notes
<!-- Anything the agent should always remember. -->
"""

# Backwards-compatible alias.
INIT_TEMPLATE = AGENTS_TEMPLATE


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


def load_instruction_files(root: Path, cfg=None) -> list[tuple[str, str]]:
    """Load project instruction files (AGENTS.md first by default).

    The file list and per-file cap are customizable in config:
    ``agent.instructions_files`` and ``agent.instructions_chars``
    (0 = load each file in full).
    """
    names = ["AGENTS.md", ".codero/AGENTS.md", "CODERO.md"]
    cap = 0
    if cfg is not None:
        configured = cfg.get_path("agent.instructions_files", None)
        if isinstance(configured, list) and configured:
            names = [str(name) for name in configured]
        try:
            cap = int(cfg.get_path("agent.instructions_chars", 0) or 0)
        except (TypeError, ValueError):
            cap = 0
    loaded: list[tuple[str, str]] = []
    for name in names:
        try:
            path = Path(root) / name
            if path.is_file():
                content = path.read_text(encoding="utf-8", errors="replace").strip()
                if content:
                    loaded.append((name, content[:cap] if cap > 0 else content))
        except OSError:
            continue
    return loaded


MODE_SUFFIX = {
    "build": "",
    "plan": """

PLAN MODE (read-only):
- You may only inspect the codebase with read-only tools. Never edit,
  write or delete files, and never run shell commands.
- Inspect files, search, and check git status/diff to understand the task.
- Produce a clear, numbered plan: what to change, in which files, in what
  order, and how to verify it. Stop after presenting the plan.
- Switch to Build mode (shift+tab) when the user wants you to do it.""",
}


def build_context(root: Path, cfg=None) -> str:
    parts = [f"working directory: {root}"]
    git = _git_context(root)
    if git:
        parts.append(git)
    files = list_project_files(root, max_files=120, max_depth=3)
    if files:
        names = []
        for path in files:
            try:
                names.append(str(path.relative_to(root)) + ("/" if path.is_dir() else ""))
            except ValueError:
                pass
        parts.append("project tree (first 120 entries):\n" + "\n".join(names[:120]))
    for name, content in load_instruction_files(root, cfg):
        parts.append(f"instructions ({name}):\n{content}")
    return "\n\n".join(parts)


class Agent:
    def __init__(self, root: Path, cfg, provider, confirm_fn=None, on_event=None):
        self.root = Path(root)
        self.cfg = cfg
        self.provider = provider
        self.confirm_fn = confirm_fn
        self.on_event = on_event
        self.agent_mode = "build"  # "build" (full tools) | "plan" (read-only)
        self.history: list[dict] = [
            {"role": "system", "content": self._system_content()},
        ]
        self.tool_ctx = ToolContext(
            root=self.root,
            max_output_chars=int(cfg.get_path("agent.tool_output_chars", 0) or 0),
            command_timeout=int(cfg.get_path("agent.command_timeout", 0) or 0),
            search_files=int(cfg.get_path("agent.search_files", 2000) or 2000),
            search_hits=int(cfg.get_path("agent.search_hits", 200) or 200),
            block_destructive=bool(cfg.get_path("safety.block_destructive", True)),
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

    def _system_content(self) -> str:
        return SYSTEM_TEMPLATE.format(context=build_context(self.root, self.cfg)) \
            + MODE_SUFFIX.get(self.agent_mode, "")

    def set_mode(self, mode: str) -> None:
        """Switch agent: 'build' (full tools) or 'plan' (read-only)."""
        if mode not in MODE_SUFFIX or mode == self.agent_mode:
            return
        self.agent_mode = mode
        self.refresh_system_prompt()
        self.emit({"type": "agent_mode", "mode": mode})

    def refresh_system_prompt(self) -> None:
        """Rebuild the system prompt (e.g. after editing AGENTS.md)."""
        if self.history and self.history[0]["role"] == "system":
            self.history[0]["content"] = self._system_content()

    def trim_history(self) -> None:
        """Drop oldest user turns (never orphaning a tool result) if over budget.

        A limit of 0 (the default) means unlimited: history is never trimmed.
        """
        limit = int(self.cfg.get_path("agent.context_chars", 0) or 0)
        if limit <= 0:
            return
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

    def compact(self) -> None:
        """Summarise the conversation into one message (opencode /compact).

        Replaces history with [system, summary] so long sessions stay
        light. Runs in the caller's thread; reports via events.
        """
        if len(self.history) <= 2:
            self.emit({"type": "error", "text": "nothing to compact yet — have a conversation first"})
            return
        transcript = []
        total = 0
        for msg in self.history[1:]:
            content = str(msg.get("content", ""))
            if not content:
                continue
            if total > 60_000:
                break
            total += len(content)
            label = {"user": "User", "assistant": "Codero", "tool": "Tool result"}.get(msg["role"], msg["role"])
            transcript.append(f"{label}: {content[:4000]}")
        if not transcript:
            self.emit({"type": "error", "text": "nothing to compact yet"})
            return
        try:
            response = self.provider.chat(
                [{"role": "system", "content": "You compact AI coding-agent conversations. "
                                                "Summarise the transcript concisely, preserving: the user's "
                                                "goal, decisions made, files changed, open questions and "
                                                "next steps. Write it as a brief the agent can act on."},
                 {"role": "user", "content": "\n\n".join(transcript)}],
                tools=[], on_token=None,
                temperature=0.1, max_tokens=2048)
        except Exception as exc:
            self.emit({"type": "error", "text": f"compact failed: {exc}"})
            return
        if not response.text:
            self.emit({"type": "error", "text": "compact returned no summary"})
            return
        self.history = [self.history[0],
                        {"role": "user", "content": "[Compacted previous conversation]\n" + response.text}]
        self.emit({"type": "compact_done", "messages": len(transcript)})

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
        max_steps = int(self.cfg.get_path("agent.max_steps", 0) or 0)
        steps = range(max_steps) if max_steps > 0 else iter(int, 1)  # 0 = unlimited
        for _step in steps:
            if self.interrupt.is_set():
                self.emit({"type": "error", "text": "Interrupted by user."})
                return
            self.trim_history()
            # Plan mode is read-only: only expose inspection tools.
            schemas = get_tool_schemas()
            if self.agent_mode == "plan":
                schemas = [s for s in schemas if s["function"]["name"] in READ_TOOLS]
            try:
                response = self.provider.chat(
                    self.history, schemas,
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
                    "content": self.tool_ctx.cap(result),
                })
        # Only reachable when max_steps > 0 (unlimited loops run until the
        # model answers or the user interrupts).
        self.emit({"type": "error",
                   "text": f"reached max_steps ({max_steps}) without a final answer."})
        self.emit({"type": "turn_done"})
