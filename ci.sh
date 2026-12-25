#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
umask 077

# Leave room for the runner to stop a stalled check and save its receipt.
exec timeout --kill-after=1s 58s python3 -B scripts/ci/local_ci.py "$@"
