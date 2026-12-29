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
if ! command -v podman >/dev/null 2>&1; then
    echo "Rootless Podman is required on the host (command 'podman' not found)." >&2
    exit 2
fi

exec "$PYTHON_BIN" -B "$ROOT/packaging/fedora/build_fedora_rpm.py" "$@"
