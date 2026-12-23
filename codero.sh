#!/bin/sh
# Run Codero straight from a clone — no install needed.
#   ./codero.sh --demo
DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHONPATH="$DIR${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m codero "$@"
