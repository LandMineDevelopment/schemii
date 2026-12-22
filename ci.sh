#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

python=python3
if [[ -x .venv/bin/python ]]; then
  python=.venv/bin/python
fi
exec timeout --kill-after=3s 175s "${SCHEMII_CI_PYTHON:-$python}" scripts/ci/local_ci.py "$@"
