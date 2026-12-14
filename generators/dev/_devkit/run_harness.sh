#!/usr/bin/env bash
# Keep per-splint launchers thin; the shared manager owns dispatch and completion.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
exec "$ROOT/node_modules/.bin/tsx" "$ROOT/src/rhino/run.ts" --dev-harness "$@"
