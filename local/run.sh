#!/usr/bin/env bash
# Runs the optional Floci local integration harness (one command).
#   ./local/run.sh             full run with teardown
#   ./local/run.sh --keep      leave Floci running afterwards
#   ./local/run.sh --teardown  tear down a previous --keep run
set -euo pipefail
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$script_dir/harness.py" "$@"
