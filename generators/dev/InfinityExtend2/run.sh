#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export TIMEOUT="${TIMEOUT:-300}"
exec "$HERE/../_devkit/run_harness.sh" "$HERE/harness.py" "$@"