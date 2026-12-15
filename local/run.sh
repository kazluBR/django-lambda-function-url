#!/usr/bin/env bash
# Runs the optional Floci local integration harness (one command).
#   ./local/run.sh             full run; both environments stay up
#                              for manual testing (keep is default)
#   ./local/run.sh --no-keep   full run with teardown at the end
#   ./local/run.sh --teardown  tear down a previous kept run
#                              (required before re-running)
set -euo pipefail
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$script_dir/harness.py" "$@"
