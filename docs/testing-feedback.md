# Checking a change

Use one short check for the behavior you changed. Stop within three minutes.
If the check needs more time, narrow the example and record what remains unverified.

## During development

Preview the checks with `./ci.sh --plan --base origin/main`. This reads the
checkout without running checks or writing a receipt. Use `--base REF` to
compare with a different branch. The default is `origin/main`.

Run `./ci.sh` or `npm test` for offline feedback in **under 60 seconds**.
Checks time out and fail after 55 seconds, leaving time for cleanup. CI checks
the diff, compiles changed Python and checks JavaScript and shell syntax.
Python application changes also load the app with in-memory metadata.

- Across `src/schemii/common`, Python imports must stay independent of Schemii,
  Schemoo, Schemer and the AI product. For example, `from schemii.common import ai`
  passes and `from schemii import ai` fails. The same rule covers relative
  imports and imports through `src.schemii`.
- Only an engine's own package can import its implementation. CI scans tracked
  and untracked Python files, stubs and `PY` or `PYTHON` shell heredocs, including
  scripts and type-only imports. Only `common/backends/registry.py` declares
  the fixed provider entry points. Keep module names independent of profiles.
  The static check follows aliases and common loader calls. It cannot prove
  what arbitrary Python or shell code will load.
- Under `src`, use target drivers only inside their providers. The metadata
  database owns its PostgreSQL driver. Metadata callers may import the JSON
  adapter, lock exception and DSN parser they need.
- New and changed Python, JS/TS, shell, SQL, HTML and CSS files may have up to
  500 physical lines. A larger file may only stay at or below its length at
  the same path in the Git merge base. Local edits and untracked files count.
- Keep automated tests **under 5,000 physical lines** across the checkout,
  including blanks, comments and helpers. 4,999 passes and 5,000 fails.
  Count test, spec, unit and e2e directories, conventional test/spec filenames,
  Python's default `unittest` pattern `test*.py`, `dev/*_contract.py` and
  `scripts/smoke-*.py`. This includes the launcher's `--test-ai-metadata`
  contract and the tests in `ai/prototype/test/`. Count source under
  `testing/`, including load and browser verification code.

  Exclude manual QA, database setup, agent and CI infrastructure (including
  `scripts/ci/test_selection.py`), ignored files and generated data. Named tests
  still count inside the harness and database directories. The inventory also
  excludes the benchmark `scripts/console_memory_probe.py`, static analysis
  in `scripts/check_python_quality.py` and `scripts/check_runtime_parity.py`,
  and backup and restore commands in `dev/recovery/`.

On success or failure, `.schemii/local-ci/run-*/receipt.json` records the
revision, dirty flag, comparison base, timings, step outcomes and test inventory
privately for Insights. CI reports zero tests run and marks checks skipped
after a failure as `not_run`. This feedback provides no deployment or release
acceptance.

For behavior, keep a disposable example under ignored `.schemii/`. Exercise
the affected operation and its most important failure or recovery case.
For example, open a tiny SQLite snapshot and a PostgreSQL workspace and
check that each shows its own tables. Let the database execute SQL. Compare
the result the user sees with the expected result.

## Offline Schemer cache check

In Agent Sandbox, call `sandbox_create` with the absolute worktree as `workspace`
and `template: "schemer-cache"`. Leave networking off. Pass the returned `run`,
`check: true` and this command to `sandbox_shell` to check the one-row limit and
recovery without installing packages or starting the app.

```sh
node --input-type=module <<'JS' 2>&1 | tee /artifacts/cache.log
import assert from 'node:assert/strict';
import { CacheBudget } from './src/schemii/schemer/web/result-cache.js';
const budget = new CacheBudget({ rows: 1 });
const bytes = budget.take([1]);
assert(bytes > 0);
assert.equal(budget.take([2]), 0);
budget.release(bytes, 1);
assert(budget.take([2]) > 0);
console.log('Cache refused the extra row and reused the released space.');
JS
```

Require `failed: false` and `exitCode: 0`. Export `/artifacts/cache.log` with
`sandbox_export` even on failure, then always call `sandbox_destroy` for that run.

## Before pushing

For a user-facing change, start the app through [the launcher](../README.md)
and click through the affected workflow in an [isolated QA lane](../testing/harness/README.md).
Use an owned fixture. Keep a short record of the revision, action, outcome and
elapsed time. Report anything you could not exercise. Keep credentials, logs,
screenshots and data private. Reuse evidence while the relevant code is unchanged.

The previous automated suite and its CI recipes are available at
[4a43e4c1](https://github.com/LandMineDevelopment/schemii/tree/4a43e4c17cfeda07a16042fa8450111214e4a821).
The quick check emits no release receipt. GitHub Actions is disabled.
