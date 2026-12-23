"""Color themes, border styles, symbols and spinners.

A theme is plain JSON-able data — drop a file into
``~/.config/codero/themes/<name>.json`` and it appears in ``/theme``.
No code changes needed, which is the point: Codero is meant to be
customised the way a Linux desktop is customised.
"""
from __future__ import annotations

import json
from pathlib import Path

# Role -> hex colour. ``fg`` is the fallback for every other role.
DEFAULT_SYMBOLS = {
    "prompt": "❯",
    "user": "●",
    "assistant": "✦",
    "tool": "⚒",
    "ok": "✓",
    "err": "✗",
    "warn": "⚠",
    "dir": "▸",
    "file": "·",
    "dot": "•",
    "cursor": "▋",
}

DEFAULT_SPINNER = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

BORDERS = {
    "rounded": {"tl": "╭", "tr": "╮", "bl": "╰", "br": "╯", "h": "─", "v": "│"},
    "single": {"tl": "┌", "tr": "┐", "bl": "└", "br": "┘", "h": "─", "v": "│"},
    "double": {"tl": "╔", "tr": "╗", "bl": "╚", "br": "╝", "h": "═", "v": "║"},
    "heavy": {"tl": "┏", "tr": "┓", "bl": "┗", "br": "┛", "h": "━", "v": "┃"},
    "ascii": {"tl": "+", "tr": "+", "bl": "+", "br": "+", "h": "-", "v": "|"},
}


def _theme(name, palette, border="rounded", spinner=None, symbols=None, **extra):
    data = {"name": name, "palette": palette, "border": border}
    if spinner:
        data["spinner"] = spinner
    if symbols:
        data["symbols"] = symbols
    data.update(extra)
    return data


BUILTIN_THEMES: dict[str, dict] = {
    "codero": _theme("codero", {
        "fg": "#e6e8f0", "dim": "#8b93a7", "primary": "#a78bfa",
        "secondary": "#22d3ee", "accent": "#f472b6", "border": "#7c6bb3",
        "user": "#22d3ee", "assistant": "#a78bfa", "tool": "#fbbf24",
        "success": "#34d399", "error": "#f87171", "warning": "#fbbf24",
        "info": "#60a5fa", "selected_bg": "#2a2447", "banner": "#a78bfa",
        "header": "#f472b6", "selection": "#a78bfa",
    }),
    "dracula": _theme("dracula", {
        "fg": "#f8f8f2", "dim": "#6272a4", "primary": "#bd93f9",
        "secondary": "#8be9fd", "accent": "#ff79c6", "border": "#44475a",
        "user": "#8be9fd", "assistant": "#bd93f9", "tool": "#f1fa8c",
        "success": "#50fa7b", "error": "#ff5555", "warning": "#ffb86c",
        "info": "#8be9fd", "selected_bg": "#44475a", "banner": "#ff79c6",
        "header": "#ff79c6",
    }),
    "gruvbox": _theme("gruvbox", {
        "fg": "#ebdbb2", "dim": "#a89984", "primary": "#fabd2f",
        "secondary": "#8ec07e", "accent": "#fb4934", "border": "#665c54",
        "user": "#83a598", "assistant": "#fabd2f", "tool": "#d3869b",
        "success": "#b8bb26", "error": "#fb4934", "warning": "#fe8019",
        "info": "#83a598", "selected_bg": "#3c3836", "banner": "#fabd2f",
        "header": "#fe8019",
    }, border="single"),
    "nord": _theme("nord", {
        "fg": "#d8dee9", "dim": "#7b8699", "primary": "#88c0d0",
        "secondary": "#81a1c1", "accent": "#b48ead", "border": "#4c566a",
        "user": "#81a1c1", "assistant": "#88c0d0", "tool": "#ebcb8b",
        "success": "#a3be8c", "error": "#bf616a", "warning": "#ebcb8b",
        "info": "#81a1c1", "selected_bg": "#3b4252", "banner": "#88c0d0",
        "header": "#b48ead",
    }),
    "tokyonight": _theme("tokyonight", {
        "fg": "#c0caf5", "dim": "#545e7e", "primary": "#7aa2f7",
        "secondary": "#2ac3a2", "accent": "#bb9af7", "border": "#3b4261",
        "user": "#2ac3a2", "assistant": "#7aa2f7", "tool": "#e0af68",
        "success": "#9ece6a", "error": "#f7768e", "warning": "#e0af68",
        "info": "#7dcfff", "selected_bg": "#1f2335", "banner": "#bb9af7",
        "header": "#ff9e64",
    }),
    "catppuccin": _theme("catppuccin", {
        "fg": "#cdd6f4", "dim": "#7f849c", "primary": "#cba6f7",
        "secondary": "#89dceb", "accent": "#f38ba8", "border": "#45475a",
        "user": "#89dceb", "assistant": "#cba6f7", "tool": "#f9e2af",
        "success": "#a6e3a1", "error": "#f38ba8", "warning": "#f9e2af",
        "info": "#89b4fa", "selected_bg": "#313244", "banner": "#cba6f7",
        "header": "#f38ba8",
    }),
    "solarized": _theme("solarized", {
        "fg": "#839496", "dim": "#586e75", "primary": "#268bd2",
        "secondary": "#2aa198", "accent": "#d33682", "border": "#586e75",
        "user": "#2aa198", "assistant": "#268bd2", "tool": "#b58900",
        "success": "#859900", "error": "#dc322f", "warning": "#cb4b16",
        "info": "#2aa198", "selected_bg": "#073642", "banner": "#d33682",
        "header": "#cb4b16",
    }, border="double"),
    "rose-pine": _theme("rose-pine", {
        "fg": "#e0def4", "dim": "#908caa", "primary": "#c4a7e7",
        "secondary": "#ebbcba", "accent": "#eb6f92", "border": "#403d52",
        "user": "#ebbcba", "assistant": "#c4a7e7", "tool": "#f6c177",
        "success": "#31748f", "error": "#eb6f92", "warning": "#f6c177",
        "info": "#9ccfd8", "selected_bg": "#26233a", "banner": "#eb6f92",
        "header": "#f6c177",
    }),
    "cyberpunk": _theme("cyberpunk", {
        "fg": "#f8f8f8", "dim": "#9e9e9e", "primary": "#fcee0a",
        "secondary": "#00e5ff", "accent": "#ff003c", "border": "#fcee0a",
        "user": "#00e5ff", "assistant": "#fcee0a", "tool": "#ff003c",
        "success": "#00ff9d", "error": "#ff003c", "warning": "#ff9f1c",
        "info": "#00e5ff", "selected_bg": "#2b2b00", "banner": "#fcee0a",
        "header": "#ff003c",
    }, border="heavy", symbols={**DEFAULT_SYMBOLS, "prompt": "»", "assistant": "◆"}),
    # Pure monochrome: bold/dim only, no colour. Great for old terminals
    # and for people who just want to read code.
    "mono": _theme("mono", {
        "fg": "#ffffff", "dim": "#aaaaaa", "primary": "#ffffff",
        "secondary": "#cccccc", "accent": "#ffffff", "border": "#888888",
        "user": "#ffffff", "assistant": "#ffffff", "tool": "#aaaaaa",
        "success": "#ffffff", "error": "#ffffff", "warning": "#aaaaaa",
        "info": "#aaaaaa", "selected_bg": "#333333", "banner": "#ffffff",
        "header": "#ffffff",
    }, border="ascii", spinner=["-", "\\", "|", "/"]),
}


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


class Theme:
    """A loaded theme: paints text with truecolor ANSI escapes."""

    def __init__(self, data: dict):
        self.name: str = data.get("name", "custom")
        self.palette: dict[str, str] = dict(data.get("palette", {}))
        self.border_style: str = data.get("border", "rounded")
        self.spinner: list[str] = list(data.get("spinner", DEFAULT_SPINNER))
        self.symbols: dict[str, str] = {**DEFAULT_SYMBOLS, **data.get("symbols", {})}
        self._cache: dict[str, str] = {}

    # -- colour plumbing -------------------------------------------------
    def raw(self, role: str) -> str:
        """ANSI code (no reset) for a role, cached; '' if role unknown."""
        if role in self._cache:
            return self._cache[role]
        hexval = self.palette.get(role) or self.palette.get("fg", "#ffffff")
        try:
            r, g, b = _hex_to_rgb(hexval)
        except (ValueError, IndexError):
            code = ""
        else:
            code = f"\x1b[38;2;{r};{g};{b}m"
        self._cache[role] = code
        return code

    def paint(self, text: str, role: str = "fg", *, bold: bool = False,
              dim: bool = False, italic: bool = False, bg: str | None = None) -> str:
        if not text:
            return text
        prefix = ""
        if bold:
            prefix += "\x1b[1m"
        if dim:
            prefix += "\x1b[2m"
        if italic:
            prefix += "\x1b[3m"
        prefix += self.raw(role)
        if bg:
            try:
                r, g, b = _hex_to_rgb(self.palette.get(bg, "#000000"))
            except (ValueError, IndexError):
                pass
            else:
                prefix += f"\x1b[48;2;{r};{g};{b}m"
        return f"{prefix}{text}\x1b[0m"

    def border_chars(self) -> dict[str, str]:
        return BORDERS.get(self.border_style, BORDERS["rounded"])

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Theme({self.name!r})"


def load_theme(name: str, search_dirs: list[Path] | None = None) -> Theme:
    """Load a theme by name: user JSON first, then builtins, then fallback."""
    if search_dirs:
        for directory in search_dirs:
            candidate = Path(directory) / f"{name}.json"
            if candidate.is_file():
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                    data.setdefault("name", name)
                    return Theme(data)
                except (OSError, json.JSONDecodeError):
                    break
    if name in BUILTIN_THEMES:
        return Theme(BUILTIN_THEMES[name])
    # Unknown name: fall back silently but keep the requested name visible.
    return Theme({**BUILTIN_THEMES["codero"], "name": name})


def available_theme_names(search_dirs: list[Path] | None = None) -> list[str]:
    names = list(BUILTIN_THEMES)
    if search_dirs:
        for directory in search_dirs:
            if Path(directory).is_dir():
                for path in sorted(Path(directory).glob("*.json")):
                    if path.stem not in names:
                        names.append(path.stem)
    return names
