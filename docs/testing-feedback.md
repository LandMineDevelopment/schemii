# Checking a change

Use one short check for the behavior you changed. Stop within three minutes.
If the check needs more time, narrow the example and record what remains unverified.

## During development

Preview the checks with `./ci.sh --plan --base origin/main`. This reads the
checkout without running checks or writing a receipt. Use `--base REF` to
compare with a different branch. The default is `origin/main`.

The plan lists paths that selected each suite in `selection`, including
untracked files, deleted files and both sides of a rename. Follow `prepare`
in order for the selected suites.

When Artisan is selected, run `npm ci` in the current worktree to install
dependencies from its `package-lock.json`. Then run
`./node_modules/.bin/playwright install chromium` for the matching Chromium
build. Do this before the first UI run and whenever the lockfile changes.

| Selected suites | How to run |
| --- | --- |
| None, including documentation only | Run `./ci.sh` or `npm test` for static checks. |
| Drill only | Run `./ci.sh` with Node.js 20 or later. No package install or app instance is needed. |
| Adapters, with or without drill | Run `./start.sh --prepare-adapters` to warm missing or stale fixture images, then `./ci.sh`. |
| Artisan, with or without drill | Run `./start.sh --prepare-artisan --base origin/main`. It prepares a fresh isolated HTTPS instance and runs `./ci.sh` under its lease. |
| Artisan and adapters, with or without drill | Warm the adapter images first, then run the Artisan command. It checks adapter readiness before preparing the instance. |

Use the same base for planning and execution. Preparation is outside the timed
gate and may require network access. In a linked checkout without a local
`.venv`, set `SCHEMII_CI_PYTHON` to the project environment's Python executable.
The gate has a budget of **under 60 seconds**, including teardown. The runner
fails at 55 seconds and the shell guard stops it at 58 seconds. Missing images
or a missing or stale UI lease fail the selected check. Use the preparation
commands in the plan to recover.

Python, SQL, migrations, dependency and fixture changes select the shared
adapter suite. Each registered engine must report the same 40–60 distinct
cases and per-case timings with no skips. The launcher provides disposable
PostgreSQL and managed SQLite fixtures.

Web assets, frontend registration, document handling and the Artisan sweep
select a single UI run. It checks ten views at 1440 and 390 pixels, including
saved role grants and a working design review, then retires the instance
before the next check. Inspect all 20 captures in the
private Artisan evidence directory printed by the launcher. If cleanup is
uncertain, keep the ownership records and investigate before running again.

Schemer changes, shared JavaScript under Schemoo or common web assets,
`package.json`, the drill test and the `schemer-cache` template select
`drill`. After any launcher suites, Node runs one offline viewer drill case.
It checks access and source changes, denial and recovery. Empty files and
skipped cases fail. With 40 cases per engine, all three suites report
101 executions across PostgreSQL, SQLite, the UI and the viewer drill.

## Static checks

CI checks the diff, compiles changed Python and checks JavaScript and shell
syntax. Python application changes also load the app with in-memory metadata.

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
  `testing/`, including load, browser verification, fixtures, ownership
  checks and cleanup helpers.

  Exclude manual QA, database setup, agent and CI infrastructure (including
  `scripts/ci/test_selection.py`), ignored files and generated data. Named tests
  still count inside the harness and database directories. The inventory also
  excludes the benchmark `scripts/console_memory_probe.py`, static analysis
  in `scripts/check_python_quality.py` and `scripts/check_runtime_parity.py`,
  and backup and restore commands in `dev/recovery/`.

On success or failure, `.schemii/local-ci/run-*/receipt.json` records the
revision, dirty flag, comparison base, timings, step outcomes and test inventory
privately for Insights. For selected suites, check the source fingerprint,
actual case and view counts, and verified cleanup. Steps after a failure are
`not_run`. The receipt provides no deployment or release acceptance.

For behavior, keep a disposable example under ignored `.schemii/`. Exercise
the affected operation and its most important failure or recovery case.
For example, open a tiny SQLite snapshot and a PostgreSQL workspace and
check that each shows its own tables. Let the database execute SQL. Compare
the result the user sees with the expected result.

## Offline Schemer checks

In Agent Sandbox, call `sandbox_create` with the absolute worktree as `workspace`
and `template: "schemer-cache"`. Leave networking off. Pass the returned `run`
and `check: true` to `sandbox_shell`. To run the viewer regression without
installing packages or starting the app, use the following command.

```sh
node --test --test-reporter=tap testing/schemer-drill.test.js 2>&1 | tee /artifacts/drill.log
```

Verify one named viewer test passed with no skips. To check the one-row limit
and cache recovery separately, use the same template with this command.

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

Require `failed: false` and `exitCode: 0`. Export each check's log with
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
