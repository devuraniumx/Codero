"""Tools the agent can call.

Every file tool goes through :func:`codero.utils.safe_join`, so the agent
can never read or write outside the project root — even if the model
asks nicely. Write operations snapshot the previous content into an undo
stack first. Shell access exists (a coding agent needs it) but dangerous
patterns are refused outright and everything else is gated by the
permission mode in the agent loop.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .utils import TEXT_EXTENSIONS, human_size, is_ignored, relative, safe_join, truncate

# Refuse outright, regardless of permission mode. Not a security boundary
# (the model already runs shell commands) — a guard against accidents.
BLOCKED_PATTERNS = [
    r"\brm\s+-rf\s+/\s*($|\s)",
    r"\brm\s+-rf\s+~",
    r"\bmkfs\b",
    r"\bdd\s+.*\bof=/dev/",
    r":\(\)\s*\{.*:\|.*\}",
    r">\s*/dev/(sd|nvme|disk)",
    r"\bshutdown\b",
    r"\breboot\b",
]

READ_TOOLS = {"read_file", "list_dir", "search_text", "git_status", "git_diff"}


@dataclass
class ToolContext:
    root: Path
    undo_stack: list[dict] = field(default_factory=list)
    max_output_chars: int = 0  # 0 = no cap
    command_timeout: int = 0  # 0 = no timeout
    search_files: int = 2000
    search_hits: int = 200
    block_destructive: bool = True

    def cap(self, text: str) -> str:
        if self.max_output_chars <= 0:
            return text
        return truncate(text, self.max_output_chars)


def _snapshot(ctx: ToolContext, path: Path) -> None:
    previous = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
    ctx.undo_stack.append({"path": str(path), "previous": previous})
    del ctx.undo_stack[:-20]  # keep memory bounded: last 20 edits


def _read_file(ctx: ToolContext, args: dict) -> str:
    path = safe_join(ctx.root, args["path"])
    if not path.is_file():
        return f"error: not a file: {args['path']}"
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(1, int(args.get("start", 1) or 1))
    end = int(args.get("end", len(lines)) or len(lines))
    selected = lines[start - 1:end]
    numbered = "\n".join(f"{start + i:>5} | {line}" for i, line in enumerate(selected))
    return ctx.cap(numbered or "(empty file)")


def _write_file(ctx: ToolContext, args: dict) -> str:
    path = safe_join(ctx.root, args["path"])
    _snapshot(ctx, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(args["content"], encoding="utf-8")
    return f"wrote {relative(ctx.root, path)} ({human_size(len(args['content']))})"


def _edit_file(ctx: ToolContext, args: dict) -> str:
    path = safe_join(ctx.root, args["path"])
    if not path.is_file():
        return f"error: not a file: {args['path']}"
    content = path.read_text(encoding="utf-8", errors="replace")
    old, new = args["old_text"], args["new_text"]
    count = content.count(old)
    if count == 0:
        return f"error: old_text not found in {args['path']}. Read the file first, then copy the exact text."
    if count > 1 and not args.get("replace_all"):
        return (f"error: old_text matches {count} places in {args['path']}; "
                f"include more surrounding context or set replace_all=true.")
    _snapshot(ctx, path)
    path.write_text(content.replace(old, new), encoding="utf-8")
    return f"edited {relative(ctx.root, path)} ({count} replacement{'s' if count > 1 else ''})"


def _delete_file(ctx: ToolContext, args: dict) -> str:
    path = safe_join(ctx.root, args["path"])
    if not path.exists():
        return f"error: no such path: {args['path']}"
    if path.is_dir():
        return f"error: refusing to delete directory: {args['path']} (delete its files first)"
    _snapshot(ctx, path)
    path.unlink()
    return f"deleted {relative(ctx.root, path)} (undo with /undo)"


def _create_dir(ctx: ToolContext, args: dict) -> str:
    path = safe_join(ctx.root, args["path"])
    path.mkdir(parents=True, exist_ok=True)
    return f"created directory {relative(ctx.root, path)}"


def _list_dir(ctx: ToolContext, args: dict) -> str:
    path = safe_join(ctx.root, args.get("path", "."))
    if not path.is_dir():
        return f"error: not a directory: {args.get('path', '.')}"
    lines = []
    for entry in sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if is_ignored(entry.name):
            continue
        suffix = "/" if entry.is_dir() else f"  ({human_size(entry.stat().st_size)})"
        lines.append(f"{entry.name}{suffix}")
    return ctx.cap("\n".join(lines) or "(empty directory)")


def _search_text(ctx: ToolContext, args: dict) -> str:
    query = args["query"]
    try:
        pattern = re.compile(query, re.IGNORECASE)
    except re.error as exc:
        return f"error: bad regex {query!r}: {exc}"
    base = safe_join(ctx.root, args.get("path", "."))
    hits: list[str] = []
    scanned = 0
    for path in sorted(base.rglob("*")) if base.is_dir() else [base]:
        if scanned >= ctx.search_files or len(hits) >= ctx.search_hits:
            break
        if path.is_dir() or is_ignored(path.name) or path.suffix.lower() not in TEXT_EXTENSIONS:
            continue
        scanned += 1
        try:
            for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if pattern.search(line):
                    hits.append(f"{relative(ctx.root, path)}:{lineno}: {line.strip()[:500]}")
                    if len(hits) >= ctx.search_hits:
                        break
        except OSError:
            continue
    if not hits:
        return f"no matches for {query!r} (scanned {scanned} files)"
    suffix = f"\n… ({ctx.search_hits}-match cap, {scanned} files scanned)" if len(hits) >= ctx.search_hits else ""
    return ctx.cap("\n".join(hits) + suffix)


def _run_command(ctx: ToolContext, args: dict) -> str:
    command = args["command"]
    if ctx.block_destructive:
        for pattern in BLOCKED_PATTERNS:
            if re.search(pattern, command, re.IGNORECASE):
                return f"error: command refused by safety filter: {command!r}"
    timeout = args.get("timeout", ctx.command_timeout)
    timeout = None if timeout in (None, 0, "") else min(int(timeout), 3600)
    try:
        proc = subprocess.run(
            command, shell=True, cwd=str(ctx.root),
            capture_output=True, text=True, timeout=timeout, errors="replace",
        )
    except subprocess.TimeoutExpired:
        return f"error: command timed out after {timeout}s: {command}"
    except OSError as exc:
        return f"error running command: {exc}"
    out = f"$ {command}\n(exit {proc.returncode})\n{proc.stdout}"
    if proc.stderr:
        out += f"\n--- stderr ---\n{proc.stderr}"
    return ctx.cap(out.strip() or "(no output)")


def _git(ctx: ToolContext, args: dict) -> str:
    cmd = ["git", "-C", str(ctx.root)] + args.get("_subcommand", "status").split()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"error: {exc}"
    if proc.returncode != 0:
        return f"not a git repository (or git unavailable): {proc.stderr.strip()[:200]}"
    return ctx.cap(proc.stdout.strip() or "(clean)")


# ---------------------------------------------------------------- registry
@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: object
    category: str  # read | write | run


def _schema(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required}


TOOLS: list[Tool] = [
    Tool("read_file", "Read a file with line numbers. Always read before editing.",
         _schema({"path": {"type": "string", "description": "Path relative to the project root"},
                  "start": {"type": "integer", "description": "First line (1-based), default 1"},
                  "end": {"type": "integer", "description": "Last line, default end of file"}},
                 ["path"]), _read_file, "read"),
    Tool("write_file", "Create or overwrite a whole file. Prefer edit_file for small changes.",
         _schema({"path": {"type": "string"}, "content": {"type": "string"}},
                 ["path", "content"]), _write_file, "write"),
    Tool("edit_file", "Replace exact text in a file. old_text must be unique unless replace_all.",
         _schema({"path": {"type": "string"}, "old_text": {"type": "string"},
                  "new_text": {"type": "string"},
                  "replace_all": {"type": "boolean", "description": "Replace every occurrence"}},
                 ["path", "old_text", "new_text"]), _edit_file, "write"),
    Tool("delete_file", "Delete a single file (undoable with /undo). Refuses directories.",
         _schema({"path": {"type": "string"}}, ["path"]), _delete_file, "write"),
    Tool("create_dir", "Create a directory (and parents).",
         _schema({"path": {"type": "string"}}, ["path"]), _create_dir, "write"),
    Tool("list_dir", "List the entries of a directory.",
         _schema({"path": {"type": "string", "default": "."}}, []), _list_dir, "read"),
    Tool("search_text", "Search file contents (regex) across the project.",
         _schema({"query": {"type": "string", "description": "Regex pattern"},
                  "path": {"type": "string", "default": ".", "description": "Subdirectory to search"}},
                 ["query"]), _search_text, "read"),
    Tool("run_command", "Run a shell command in the project root. Use for tests, builds, git.",
         _schema({"command": {"type": "string"}, "timeout": {"type": "integer", "default": 60}},
                 ["command"]), _run_command, "run"),
    Tool("git_status", "Show git status (short).",
         _schema({}, []), lambda ctx, a: _git(ctx, {"_subcommand": "status --short"}), "read"),
    Tool("git_diff", "Show git diff --stat for uncommitted changes.",
         _schema({}, []), lambda ctx, a: _git(ctx, {"_subcommand": "diff"}), "read"),
]

_BY_NAME = {tool.name: tool for tool in TOOLS}


def get_tool_schemas() -> list[dict]:
    return [
        {"type": "function",
         "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
        for t in TOOLS
    ]


def execute_tool(ctx: ToolContext, name: str, args: dict) -> str:
    tool = _BY_NAME.get(name)
    if tool is None:
        return f"error: unknown tool {name!r}. Available: {', '.join(_BY_NAME)}"
    try:
        return tool.handler(ctx, args or {})
    except ValueError as exc:  # safe_join escape etc.
        return f"error: {exc}"
    except (OSError, KeyError, TypeError) as exc:
        return f"error: {exc}"
