#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PYTHON_BIN="/usr/bin/python3"
if [[ ! -x "$PYTHON_BIN" ]]; then
    PYTHON_BIN="$(command -v python3 || true)"
fi
if [[ -z "$PYTHON_BIN" || ! -x "$PYTHON_BIN" ]]; then
    echo "python3 is required on the host." >&2
    exit 2
fi
if ! command -v hsh >/dev/null 2>&1; then
    echo "Native ALT hasher (hsh) is required on an ALT Linux machine." >&2
    exit 2
fi

exec "$PYTHON_BIN" -B "$ROOT/packaging/alt/build_rpm.py" "$@"
