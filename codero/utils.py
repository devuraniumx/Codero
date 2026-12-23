"""Small stdlib-only helpers shared by every Codero module.

Keeping this dependency-free is deliberate: Codero must run on Termux,
on bare Linux, and on tiny machines without ``pip install`` of anything.
"""
from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")

# Names that never belong in a file tree / context dump.
IGNORED_NAMES = {
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "node_modules",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".next", ".idea",
    ".DS_Store", "dist", "build", "*.pyc", ".cache", ".tox", ".nox",
}

# Directories that are scanned for search_text, kept intentionally small.
TEXT_EXTENSIONS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".toml", ".yaml", ".yml",
    ".md", ".txt", ".sh", ".html", ".css", ".go", ".rs", ".c", ".h",
    ".java", ".rb", ".php", ".xml", ".ini", ".cfg", ".lock",
}


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def visible_len(text: str) -> int:
    return len(strip_ansi(text))


def truncate(text: str, limit: int, suffix: str = "…") -> str:
    """Truncate plain text, never cutting a multi-byte character."""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(0, limit - len(suffix))] + suffix


def display_width(text: str) -> int:
    """Terminal cell width of a string (wide chars count as 2)."""
    width = 0
    for ch in strip_ansi(text):
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def wrap_text(text: str, width: int, indent: str = "") -> list[str]:
    """Wrap plain text to ``width`` cells, preserving blank lines.

    ``indent`` is prefixed to every produced line (used for chat bubbles
    inside a border). Long unbreakable words are hard-wrapped.
    """
    if width < 1:
        width = 1
    lines: list[str] = []
    for paragraph in text.split("\n"):
        if paragraph == "":
            lines.append(indent)
            continue
        current = ""
        for word in paragraph.split(" "):
            if display_width(word) > width - display_width(indent):
                # Hard-wrap an over-long word.
                if current:
                    lines.append(indent + current)
                    current = ""
                while display_width(word) > width - display_width(indent):
                    cut = width - display_width(indent)
                    taken = ""
                    for ch in word:
                        if display_width(taken + ch) > cut:
                            break
                        taken += ch
                    lines.append(indent + taken)
                    word = word[len(taken):]
                current = word
                continue
            candidate = word if not current else current + " " + word
            if display_width(candidate) > width - display_width(indent) and current:
                lines.append(indent + current)
                current = word
            else:
                current = candidate
        if current or not lines:
            lines.append(indent + current)
    return lines or [indent]


def safe_join(root: Path, path: str) -> Path:
    """Resolve ``path`` inside ``root``; refuse escapes and absolutes
    outside the project. This is the sandbox every file tool goes through."""
    root = Path(root).resolve()
    candidate = Path(path)
    if candidate.is_absolute():
        candidate = Path(os.path.relpath(candidate, Path.cwd())) if False else candidate
    resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"path escapes project root: {path!r}")
    return resolved


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num) < 1024:
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def is_ignored(name: str) -> bool:
    if name in IGNORED_NAMES:
        return True
    return any(name.endswith(suffix) for suffix in IGNORED_NAMES if suffix.startswith("*"))


def list_project_files(root: Path, max_files: int = 400, max_depth: int = 5) -> list[Path]:
    """Sorted (dirs first) walk used by the sidebar and the system prompt."""
    root = Path(root)
    found: list[Path] = []

    def walk(directory: Path, depth: int) -> None:
        if len(found) >= max_files or depth > max_depth:
            return
        try:
            entries = sorted(
                directory.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.lower()),
            )
        except OSError:
            return
        for entry in entries:
            if is_ignored(entry.name):
                continue
            found.append(entry)
            if len(found) >= max_files:
                return
            if entry.is_dir():
                walk(entry, depth + 1)

    walk(root, 0)
    return found


def relative(root: Path, path: Path) -> str:
    try:
        return str(Path(path).relative_to(Path(root)))
    except ValueError:
        return str(path)
