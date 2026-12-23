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

## Install tutorial

### Option 1 — one command (Linux & Termux)

```sh
git clone https://github.com/devuraniumx/Codero.git
cd Codero
./install.sh
```

The installer puts **both `codero` and `Codero`** on your PATH
(`~/.local/bin`), then verifies with `codero --version`. If it warns that
`~/.local/bin` is not on your PATH, add this line to `~/.bashrc` /
`~/.zshrc` / `~/.profile`, open a **new** terminal, and `codero` will
work from *any* directory:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

### Option 2 — pip

```sh
pip install --user .          # or: pipx install .
# ensure ~/.local/bin is on PATH, then:
codero --version
```

### Option 3 — no install, run from the clone

```sh
./codero.sh --demo
python3 -m codero --demo      # same thing, from the repo root
```

### First run

```sh
codero --demo                 # no API key needed — tour the TUI
codero                        # interactive TUI; connect a provider inside
codero -p "add tests for the parser"   # one-shot, print mode
```

## Providers — managed inside the TUI (opencode-style)

No external commands, no config-file editing. Inside Codero:

- **`Ctrl+O` / `/providers`** — provider manager: 15 built-in presets
  (OpenAI, Anthropic, Ollama, Groq, DeepSeek, Gemini, Mistral, xAI,
  OpenRouter, Together, Fireworks, Perplexity, Cerebras, LM Studio,
  demo). `Enter` connects, `a` adds a **custom provider** (id, label,
  OpenAI- or Anthropic-compatible type, base URL, key env var or stored
  key, models), `d` deletes a custom one.
- **`Ctrl+M` / `/models`** — model picker for the active provider
  (`a` adds a model; any model name also works via `/model <name>`).

Providers persist to `~/.config/codero/config.json` automatically.
Custom providers accept any OpenAI-compatible or Anthropic endpoint —
local servers, private gateways, whatever you point them at.

| Provider | Env var for the key |
|---|---|
| OpenAI | `OPENAI_API_KEY` / `CODERO_API_KEY` |
| Anthropic | `ANTHROPIC_API_KEY` |
| Ollama / LM Studio (local) | none |
| Groq, DeepSeek, Mistral, Gemini, xAI, … | `<NAME>_API_KEY` (set it in `/providers`) |
| Demo (mock) | none — `codero --demo` |

## AGENTS.md — your project's brain

Codero loads **instruction files** into the system prompt on every run.
`AGENTS.md` (project root) is the primary one — customize it freely:

```sh
codero          # then: /init      creates a template AGENTS.md
                #        /edit-agents  opens it in $EDITOR from the TUI
                #        /agents     shows what was loaded
```

The default load list is `AGENTS.md`, `.codero/AGENTS.md`, `CODERO.md`
(legacy) — fully configurable via `agent.instructions_files`. Put build
commands, conventions, and "do not" rules there; the agent follows them.

## No limits

Codero ships with **unlimited** agent steps, context history, tool
output, and chat entries by default (`0` in config = unlimited). The
only guardrail is an opt-out destructive-command filter
(`safety.block_destructive: true`). Caps exist in config if you ever
want them — the agent itself never stops early.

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
environment variables, then by CLI flags. Providers are edited from the
TUI (`/providers`); everything else is JSON. See
[`examples/config.json`](examples/config.json).

```jsonc
{
  "provider": "openai",     // active provider id (managed via /providers)
  "providers": {            // custom providers added from the TUI
    "myapi": { "type": "openai", "base_url": "https://api.example.com/v1",
               "api_key_env": "MYAPI_KEY", "models": ["m1"], "default_model": "m1" }
  },
  "theme": "dracula",
  "layout": "sidebar",
  "banner": "auto",          // auto | big | small | tiny | off
  "permission": "confirm",   // yolo | confirm | strict
  "agent": {
    "max_steps": 0,          // 0 = unlimited
    "context_chars": 0,     // 0 = never trim history
    "tool_output_chars": 0, // 0 = full tool output
    "instructions_files": ["AGENTS.md", ".codero/AGENTS.md", "CODERO.md"]
  },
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

See [AGENTS.md](#agentsmd--your-projects-brain) above. `AGENTS.md` is
loaded on every run; edit it with `/edit-agents` right from the TUI.

## Development

```sh
python3 -m unittest discover -s tests -v   # stdlib unittest, no deps
```

Architecture: `codero/tui.py` (ANSI engine) · `codero/agent.py` (tool loop)
· `codero/providers.py` (OpenAI-compatible streaming + Anthropic + mock) ·
`codero/tools.py` (sandboxed tools) · `codero/themes.py` / `codero/config.py`.

## License

MIT
