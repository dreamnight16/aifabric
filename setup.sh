#!/usr/bin/env bash
# aifabric — first-time developer setup
#
# Usage: ./setup.sh
#
# Idempotent and safe to re-run: creates a project-local .venv only if absent,
# installs the package in editable mode with dev dependencies, then runs the
# test suite. All side effects stay inside the repo (nothing in .env or config
# is created — that's your job).
set -euo pipefail

cd "$(dirname "$0")"

PYTHON_BIN="${PYTHON:-python3}"

echo "=== aifabric setup ==="

# 1. Prerequisite: Python 3.10+
command -v "$PYTHON_BIN" >/dev/null 2>&1 || {
  echo "Error: '$PYTHON_BIN' not found. Install Python 3.10+ and ensure it is on PATH." >&2
  exit 1
}
if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)'; then
  echo "Error: Python 3.10+ is required." >&2
  exit 1
fi

# 2. Create a project-local virtualenv if it doesn't exist yet.
if [ ! -d .venv ]; then
  echo "Creating virtualenv with $PYTHON_BIN..."
  "$PYTHON_BIN" -m venv .venv
fi

# shellcheck source=/dev/null
source .venv/bin/activate

# 3. Install the package in editable mode with dev dependencies.
echo "Installing aifabric (editable) with dev dependencies..."
python -m pip install --upgrade pip >/dev/null
python -m pip install -e '.[dev]'

# 4. Run the test suite.
echo "Running tests..."
python -m pytest

echo ""
echo "=== Setup complete! ==="
echo ""
echo "Next steps:"
echo "  source .venv/bin/activate"
echo "  cp examples/config.example.yaml config.yaml   # then edit it"
echo "  aifabric serve       # start the router (gateway) on :4000"
echo "  aifabric agent       # start the per-node telemetry agent on :9888"
echo "  aifabric peers       # list peers the gateway knows about"
echo "  aifabric models      # list models across the mesh"
echo ""
echo "Using Claude Code? CLAUDE.md has the full project context."
