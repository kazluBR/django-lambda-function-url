#!/usr/bin/env bash
# Runs the optional Floci local integration harness (one command).
#   ./local/run.sh             full run; both environments stay up
#                              for manual testing (keep is default)
#   ./local/run.sh --no-keep        full run, fast cleanup at end
#   ./local/run.sh --teardown       fast-clean a previous kept run
#   ./local/run.sh --full-teardown  sls remove + terraform destroy,
#                                   then fast cleanup (opt-in)
#   ./local/run.sh --admin-password staging
#                                   print Admin credentials from
#                                   emulated SSM and exit
# A plain re-run fast-cleans the previous environment first.
set -euo pipefail
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! command -v python3 >/dev/null 2>&1; then
  # Record wrapper failures in the same log users send when
  # reporting a run; harness.py cannot log if Python is missing.
  mkdir -p "$script_dir/.work"
  printf '%s\n' "[floci-harness] FAILED: Python 3.11+ not found on PATH. Install it and re-run." >> "$script_dir/.work/harness.log"
  printf '%s\n' "Python 3.11+ not found on PATH. Install it and re-run." >&2
  exit 1
fi
exec python3 "$script_dir/harness.py" "$@"
