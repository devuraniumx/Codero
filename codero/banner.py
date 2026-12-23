"""ASCII art banners for Codero.

Three sizes so the same banner works on a 200-column desktop terminal
and a 40-column Termux phone session. Picked automatically by width,
and switchable with ``/banner on|off|small``.
"""

BIG_BANNER = [
    " ██████╗ ██████╗ ██████╗ ███████╗██████╗  ██████╗ ",
    "██╔════╝██╔═══██╗██╔═══██╗██╔════╝██╔══██╗██╔═══██╗",
    "██║     ██║   ██║██║   ██║█████╗  ██████╔╝██║   ██║",
    "██║     ██║   ██║██║   ██║██╔══╝  ██╔══██╗██║   ██║",
    "╚██████╗╚██████╔╝╚██████╔╝███████╗██║  ██║╚██████╔╝",
    " ╚═════╝ ╚═════╝  ╚═════╝ ╚══════╝╚═╝  ╚═╝ ╚═════╝ ",
]

SMALL_BANNER = [
    " ██████╗ ██████╗ ██████╗ ",
    "██╔════╝██╔═══██╗██╔═══██╗",
    "██║     ██║   ██║██║   ██║",
    "██║     ██║   ██║██║   ██║",
    "╚██████╗╚██████╔╝╚██████╔╝",
    " ╚═════╝ ╚═════╝  ╚═════╝ ",
]

TINY_BANNER = ["CODERO"]

TAGLINE = "terminal AI coding agent  ·  lightweight · touch-friendly · zero dependencies"
TAGLINE_SHORT = "AI coding agent · zero deps"


def get_banner(width: int, mode: str = "auto") -> list[str]:
    """Return banner lines (plain text) fitted to ``width``.

    ``mode``: ``auto`` | ``big`` | ``small`` | ``tiny`` | ``off``
    """
    if mode == "off":
        return []
    if mode == "auto":
        if width >= 48:
            mode = "big"
        elif width >= 26:
            mode = "small"
        else:
            mode = "tiny"
    art = {"big": BIG_BANNER, "small": SMALL_BANNER, "tiny": TINY_BANNER}[mode]
    lines = list(art)
    if mode == "tiny":
        lines.append(TAGLINE_SHORT)
    elif mode != "small" or width >= 48:
        lines.append(TAGLINE)
    return lines
