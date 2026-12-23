#!/bin/sh
# Codero installer — Linux and Termux (Android).
#
#   curl -fsSL https://raw.githubusercontent.com/devuraniumx/Codero/main/install.sh | sh
#   ./install.sh            # from a clone
#
# No dependencies beyond Python 3.9+. RAM footprint stays ~15-25 MB.
set -eu

if [ -n "${TERMUX_VERSION:-}" ]; then
    echo "Detected Termux (Android). Installing python + git…"
    pkg install -y python git >/dev/null 2>&1 || pkg install -y python git
fi

command -v python3 >/dev/null 2>&1 || { echo "python3 is required but not found."; exit 1; }
python3 --version

SCRIPT_DIR="$(cd "$(dirname "$0")" 2>/dev/null && pwd || true)"
if [ -f "$SCRIPT_DIR/pyproject.toml" ]; then
    echo "Installing Codero from $SCRIPT_DIR …"
    if python3 -m pip --version >/dev/null 2>&1; then
        python3 -m pip install --user --force-reinstall "$SCRIPT_DIR"
        echo "Done. Run: codero --demo"
    else
        echo "pip not available — installing a launcher instead."
        mkdir -p "$HOME/.local/bin"
        printf '#!/bin/sh\nPYTHONPATH="%s${PYTHONPATH:+:$PYTHONPATH}"\nexec python3 -m codero "$@"\n' \
            "$SCRIPT_DIR" > "$HOME/.local/bin/codero"
        chmod +x "$HOME/.local/bin/codero"
        echo "Done. Run: codero --demo"
    fi
else
    echo "Cloning Codero…"
    command -v git >/dev/null 2>&1 || { echo "git is required to install."; exit 1; }
    git clone https://github.com/devuraniumx/Codero.git "$HOME/Codero"
    cd "$HOME/Codero"
    if python3 -m pip --version >/dev/null 2>&1; then
        python3 -m pip install --user --force-reinstall .
    else
        mkdir -p "$HOME/.local/bin"
        cp codero.sh "$HOME/.local/bin/codero"
        chmod +x "$HOME/.local/bin/codero"
    fi
    echo "Done. Run: codero --demo"
fi

echo
echo "Next steps:"
echo "  codero --demo                       # key-free tour"
echo "  export CODERO_API_KEY=sk-...        # then: codero"
echo "  codero --provider ollama --model qwen2.5-coder:7b   # local models"
echo "  codero --init-config                # editable JSON config"
