# Codero

```
 ██████╗ ██████╗ ██████╗ ███████╗██████╗  ██████╗ 
██╔════╝██╔═══██╗██╔═══██╗██╔════╝██╔══██╗██╔═══██╗
██║     ██║   ██║██║   ██║█████╗  ██████╔╝██║   ██║
██║     ██║   ██║██║   ██║██╔══╝  ██╔══██╗██║   ██║
╚██████╗╚██████╔╝╚██████╔╝███████╗██║  ██║╚██████╔╝
 ╚═════╝ ╚═════╝  ╚═════╝ ╚══════╝╚═╝  ╚═╝ ╚═════╝ 
```

**A terminal AI coding agent with a high-class TUI — lightweight,
touch-friendly, and customisable at Linux level.**

- **Zero dependencies.** Pure Python 3.9+ standard library. No `pip install`
  of anything, no Node, no Electron. It just runs.
- **Tiny RAM footprint (~15–25 MB).** Hand-rolled ANSI TUI with diff-based
  redraws, bounded history, capped tool outputs. Comfortable on a phone.
- **Runs on Termux (Android)** and any Linux terminal. Mouse/touch support
  (tap, scroll wheel, drag the sidebar divider) via SGR mouse reporting.
- **Fully customisable:** 10 built-in themes, 4 layouts, borders, symbols,
  spinners, keybindings, permission modes — all from JSON config. Drop a
  theme JSON file in `~/.config/codero/themes/` and it appears in `/theme`.
- **Real agent loop:** read / write / edit / search / run commands / git,
  sandboxed to the project root, with undo, confirmations and context
  trimming.
- **Any model:** OpenAI-compatible APIs (with streaming), Anthropic, local
  Ollama / LM Studio — or the key-free `--demo` mock provider.

## Quick start

```sh
git clone https://github.com/devuraniumx/Codero.git
cd Codero
./codero.sh --demo            # no API key needed — tour the TUI

export CODERO_API_KEY=sk-...
./codero.sh                    # interactive TUI

./codero.sh -p "add tests for the parser"   # one-shot, print mode
```

Install properly (adds a `codero` command to `~/.local/bin`):

```sh
./install.sh
# or, on Termux: pkg install python git, then ./install.sh
```

## Providers

| Provider | Command | Key |
|---|---|---|
| OpenAI / any OpenAI-compatible | `codero --model gpt-4o-mini` | `CODERO_API_KEY` or `OPENAI_API_KEY` |
| Anthropic | `codero --provider anthropic --model claude-sonnet-4-5` | `ANTHROPIC_API_KEY` |
| Ollama (local) | `codero --provider ollama --model qwen2.5-coder:7b` | none |
| LM Studio / vLLM | `codero --base-url http://localhost:1234/v1` | none |
| Demo (mock) | `codero --demo` | none |

## The TUI

- **Chat + input + status bar** always; file **sidebar** and a docked
  **tool-output pane** in the `sidebar` layout. Layouts: `sidebar`, `chat`,
  `split`, `focus`. Below 60 columns Codero switches to a compact mobile
  layout automatically.
- **Touch / mouse:** tap files in the sidebar (double-tap to preview),
  scroll wheel scrolls panes, drag the sidebar divider to resize it, tap
  the `[theme] [help] [clear]` header chips.
- **Slash commands:** `/theme`, `/layout`, `/model`, `/permission`,
  `/banner`, `/new`, `/save`, `/load`, `/history`, `/status`, `/diff`,
  `/undo`, `/init`, `/files`, `/tools`, `/config`, `/help`, `/quit`.
- **Command palette:** `Ctrl+P` — fuzzy launcher for actions.
- **Keyboard:** `Enter` send, `Ctrl+J` newline, `Ctrl+↑/↓` history,
  `Ctrl+S` sidebar, `Ctrl+T` theme, `Ctrl+B` tool pane, `Tab` cycle focus,
  `Ctrl+C` interrupt / quit. **All remappable** in config.

## Configuration

`~/.config/codero/config.json` (create with `codero --init-config`),
overridden by `.codero/config.json` in a project, then by `CODERO_*`
environment variables, then by CLI flags. See
[`examples/config.json`](examples/config.json).

```jsonc
{
  "provider": "openai",
  "model": "gpt-4o-mini",
  "theme": "dracula",
  "layout": "sidebar",
  "banner": "auto",          // auto | big | small | tiny | off
  "permission": "confirm",   // yolo | confirm | strict
  "ui": { "border": "rounded", "mouse": true, "sidebar_width": 28 },
  "keybindings": { "quit": ["ctrl-c"], "submit": ["enter"] }
}
```

Themes are plain data — copy [`examples/themes/sunset.json`](examples/themes/sunset.json)
to `~/.config/codero/themes/sunset.json` and `/theme sunset`.

## Permissions & safety

- `yolo` — never ask. `confirm` (default) — ask before writes / shell
  commands. `strict` — ask before every tool call.
- File tools are jailed to the project root; destructive shell patterns
  (`rm -rf /`, `mkfs`, …) are refused outright.
- Every write snapshots the previous content — undo with `/undo`.

## Project instructions

Drop a `CODERO.md` in your project (`/init` creates a template) — the
agent reads it on every run.

## Development

```sh
python3 -m unittest discover -s tests -v   # stdlib unittest, no deps
```

Architecture: `codero/tui.py` (ANSI engine) · `codero/agent.py` (tool loop)
· `codero/providers.py` (OpenAI-compatible streaming + Anthropic + mock) ·
`codero/tools.py` (sandboxed tools) · `codero/themes.py` / `codero/config.py`.

## License

MIT
