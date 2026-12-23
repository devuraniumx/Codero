#!/bin/sh
# Codero installer — Linux and Termux (Android).
#
#   git clone https://github.com/devuraniumx/Codero.git && cd Codero && ./install.sh
#
# What it does:
#   1. Installs Python 3.9+ / git on Termux if missing.
#   2. pip-installs Codero into ~/.local (no dependencies at all).
#   3. Makes `codero` — and `Codero` — work from any directory, by
#      putting the launcher on your PATH (~/.local/bin).
#   4. Verifies the install with `codero --version`.
set -eu

REPO="https://github.com/devuraniumx/Codero.git"

if [ -n "${TERMUX_VERSION:-}" ]; then
    echo "Detected Termux (Android). Installing python + git…"
    pkg install -y python git >/dev/null 2>&1 || pkg install -y python git
fi

command -v python3 >/dev/null 2>&1 || { echo "python3 is required but not found."; exit 1; }
python3 --version

SCRIPT_DIR="$(cd "$(dirname "$0")" 2>/dev/null && pwd || true)"
if [ ! -f "$SCRIPT_DIR/pyproject.toml" ]; then
    echo "Cloning Codero…"
    command -v git >/dev/null 2>&1 || { echo "git is required to install."; exit 1; }
    git clone "$REPO" "$HOME/Codero"
    SCRIPT_DIR="$HOME/Codero"
    cd "$SCRIPT_DIR"
fi

echo "Installing Codero from $SCRIPT_DIR …"
INSTALLED=0
if python3 -m pip --version >/dev/null 2>&1; then
    if python3 -m pip install --user --force-reinstall "$SCRIPT_DIR"; then
        INSTALLED=1
    else
        echo "pip install failed — falling back to a launcher script."
    fi
fi

BIN_DIR="$HOME/.local/bin"
mkdir -p "$BIN_DIR"
if [ "$INSTALLED" -eq 1 ] && command -v codero >/dev/null 2>&1; then
    echo "pip installed the 'codero' command."
    ln -sf "$(command -v codero)" "$BIN_DIR/Codero" 2>/dev/null || true
elif [ "$INSTALLED" -eq 1 ]; then
    # pip --user installed it, but ~/.local/bin is not on PATH yet.
    echo "Installed, but $BIN_DIR is not on your PATH yet — adding it for you below."
    ln -sf "$BIN_DIR/codero" "$BIN_DIR/Codero" 2>/dev/null || true
else
    # No pip: run from the clone via PYTHONPATH shims.
    printf '#!/bin/sh\nPYTHONPATH="%s${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m codero "$@"\n' \
        "$SCRIPT_DIR" > "$BIN_DIR/codero"
    chmod +x "$BIN_DIR/codero"
    ln -sf "$BIN_DIR/codero" "$BIN_DIR/Codero"
    echo "Launcher installed (PYTHONPATH shim) in $BIN_DIR."
fi

# PATH fix — this is what makes `codero` / `Codero` work everywhere.
# If ~/.local/bin is missing from PATH, add it to the shell profiles
# (idempotently) instead of just warning, and use it for this script too.
PATH_LINE='export PATH="$HOME/.local/bin:$PATH"'
case ":$PATH:" in
    *":$BIN_DIR:"*)
        # Already on PATH for this shell — nothing to do.
        ;;
    *)
        ADDED=""
        for PROFILE in "$HOME/.bashrc" "$HOME/.profile" "$HOME/.zshrc"; do
            # Only touch profiles that exist (or ~/.bashrc, which Termux
            # and bash use by default even if it does not exist yet).
            if [ -f "$PROFILE" ] || [ "$PROFILE" = "$HOME/.bashrc" ]; then
                if ! grep -qF '.local/bin' "$PROFILE" 2>/dev/null; then
                    printf '\n# Codero\n%s\n' "$PATH_LINE" >> "$PROFILE"
                    ADDED="$ADDED $PROFILE"
                fi
            fi
        done
        if [ -n "$ADDED" ]; then
            echo
            echo "✓ Added $BIN_DIR to PATH in:$ADDED"
            echo "  Open a new terminal (or run: source ~/.bashrc) and"
            echo "  'codero' / 'Codero' will work from any directory."
        else
            echo
            echo "⚠️  $BIN_DIR is not in your PATH. Add this to ~/.bashrc"
            echo "    and open a new terminal:"
            echo
            echo "        $PATH_LINE"
            echo
        fi
        PATH="$BIN_DIR:$PATH"
        export PATH
        ;;
esac

# Verify.
if "$BIN_DIR/codero" --version >/dev/null 2>&1; then
    "$BIN_DIR/codero" --version
    echo "✓ Codero is installed. Try:  codero --demo"
else
    echo "Install finished, but verification failed — open a new terminal"
    echo "(so PATH is refreshed) and run:  codero --version"
fi

echo
echo "Next steps:"
echo "  codero --demo                       # key-free tour (no API key)"
echo "  codero                              # interactive TUI — /providers to connect"
echo "  codero --provider ollama --model qwen2.5-coder:7b   # local models"
echo "  codero --init-config                # editable JSON config"
