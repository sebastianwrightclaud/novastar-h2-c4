#!/usr/bin/env bash
# Run the hardware-free test suite for the NovaStar H2 driver.
#
#   tests/run.sh                    # every test, on Lua 5.1 and LuaJIT 2.1
#   RUNTIMES=luajit21 tests/run.sh  # one runtime only
#   tests/run.sh -k selftest        # extra args go to unittest (-k pattern, -f, ...)
#   PYTHON=/path/to/python tests/run.sh   # use an interpreter that already has lupa
#   H2TEST_ECHO=1 tests/run.sh      # echo the driver's print() output
#
# Without $PYTHON it creates tests/.venv (git-ignored) with lupa on first run.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ -n "${PYTHON:-}" ]; then
  PY="$PYTHON"
else
  VENV="$ROOT/tests/.venv"
  if [ ! -x "$VENV/bin/python" ]; then
    echo "Creating $VENV (lupa)..." >&2
    python3 -m venv "$VENV"
    "$VENV/bin/python" -m pip install --quiet --upgrade pip
    "$VENV/bin/python" -m pip install --quiet "lupa>=2.0"
  fi
  PY="$VENV/bin/python"
fi

if ! "$PY" -c "import lupa.lua51, lupa.luajit21" >/dev/null 2>&1; then
  echo "error: $PY cannot import lupa.lua51 / lupa.luajit21 (pip install 'lupa>=2.0')" >&2
  exit 2
fi

export RUNTIMES="${RUNTIMES:-lua51 luajit21}"
export TZ=UTC
export PYTHONDONTWRITEBYTECODE=1

exec "$PY" -m unittest discover -s tests -t . -v "$@"
