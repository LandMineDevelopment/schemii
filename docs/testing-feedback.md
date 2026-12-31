# Checking a change

Review the diff and existing evidence first. Commit reusable regression
tests with the changes they protect. Add cases for distinct gaps and combine
duplicates. Run only the subset relevant to this PR. Reuse results when the
source and scope still match. Keep disposable data, logs and generated output
private under the ignored `.schemii/` directory. The test line count is
informational.

**Each PR has three minutes of testing in total.** Add the elapsed time of
all checks across contributors, including parallel runs, failed attempts and
retries. Share the running total at handoff and check what remains before
starting another check. Narrow the example to fit or stop and report the gap.

## During development

Use `./ci.sh --plan --base origin/main` to preview the suites selected by the
diff. Planning runs no checks and writes no receipt. Use `--base REF` to
compare with a different branch. The default is `origin/main`.

For a documentation edit, a focused diff review may suffice. Preview offline
checks with `./ci.sh --static --plan` and run them with `./ci.sh --static`
outside any active Artisan lease. No launcher is needed. The static plan and
receipt show an empty `selection` and list any `omitted_suites`. These suites
did not run.

The plan lists triggering paths in `selection`, including untracked files,
deleted files and both sides of a rename. For focused feedback, choose the
relevant check and record its result and elapsed time.

- For the shared adapter cases, confirm image readiness with
  `./start.sh --check-adapters`, then run `./start.sh --test-adapters`.
  Use `./start.sh --prepare-adapters` to warm missing or stale images.
- For saved calculations and contributing records, run
  `./start.sh --test-adapters --metrics` separately with the prepared images.
  Use the paired suite’s authenticated in-memory metadata with real
  target data. Restart and upgrade proofs stay in the dedicated suites.
  Discovery and direct execution must match Explore at 210/94 under the
  required measure scope. Adding the report filter must give 10/92 in
  Explore and the shared KPI, 1/2 in the one-row regional preview, and
  1/2, 9/90 and a NULL zero-divisor result in the complete CSV (empty
  field on PostgreSQL, `\N` on managed files). The
  comparison tile divides each regional rate by the filtered rate. Its
  component exports check both inputs at both grains, including equal
  facts beyond the preview. Removing drill access and advancing the model
  revision must block the corresponding downloads. Require exit zero,
  a passed `metric-roundtrip` report with `save`, `direct`, `explore`, `preview`,
  `export`, `contributors` and `refusals` timings for every provider,
  then a separate passed cleanup record. The paired case count is unchanged.
- For PostgreSQL schema changes, use the same prepared images and run
  `./start.sh --test-adapters --ddl` separately. This checks a saved SQL export
  into an empty schema and a reviewed migration of existing rows beside
  same-named objects in another schema. It verifies catalog bindings, refusals,
  rollback, unchanged decoys and an empty second plan. The convergence stage
  also changes a default during a lock wait, verifies rollback on a failed
  baseline save, then adopts the fresh review into durable metadata and checks
  the target rows and default stayed intact. The transfer stage opens a
  portable design on upgraded metadata, copies it without writing to the
  target, then independently reviews and applies it in a new namespace.
  Check its live columns and empty second plan. Require exit zero, a passed
  `ddl-roundtrip` report with `capabilities`, `source`, `export`,
  `rollback`, `migration`, `convergence` and `transfer` timings, then a separate passed
  cleanup record. This adds no cases to the paired suite.
- For persistent managed-file registration and analytics, use the prepared
  images and run `./start.sh --test-adapters --managed`. Check that the
  `managed-files` report passed with timings for `registration` and `restart`,
  followed by a successful cleanup record.
- For working-copy recovery, use the same prepared images and run
  `./start.sh --test-adapters --recovery` separately. Require both disposable
  fixtures to pass with their own cleanup records. The `working-upgrade`
  report includes `upgrade` and its nested `handoff` check. The
  `working-recovery` report includes `interruption` and `restart`.
  Append `--upgrade` or `--claims` to select one half for focused work.
  Count each enclosing run once and verify both halves on matching source.
- For changes to working-copy assistant grants, attachment, approval or
  recovery, require both the paired adapters and a separate
  `./start.sh --test-adapters --assistant` run on the same source. Use the
  prepared images. Check for a passed `working-assistant` report with
  `review`, `approval` and `revocation` timings. Both launchers must exit
  successfully and report cleanup. Reuse matching CI adapter results.
- For shared metadata and process lifetimes, use the prepared adapter
  images and run `./start.sh --test-adapters --owners 5`. Choose a positive
  worker count that fits the disposable database and host. The fixture grows
  through 1, 3 and the requested count, omitting larger and duplicate sizes.
  One real serving lifespan first refuses a competing process. The remaining
  checks use independent repository workers, without starting a server or
  publishing a port. They exercise a shared saved target, a forced exit
  inside a transaction, surviving readers, replacement and controlled event
  expiry. The membership stage refuses stale claims and drains to one member.
  The metadata-capacity stage saturates a three-session ordinary role and
  exercises independent control, readiness, migration and recovery access.
  Run `./start.sh --test-adapters --owners 3 --files` separately for
  an `owner-files` receipt. The workers share a container. The caller's
  registry disables local file access while the destination registers
  and reads both immutable providers. Verify mutable custody transfer,
  alias fencing and cleanup there. Use the fleet rehearsal to test
  separate physical mounts.
  Use the dedicated fixture for this internal rehearsal. Production still
  admits only a single server.
  Require exit zero, one passed `owner-processes` report with the requested
  cohorts, distinct process identities, first and repeat timings, loss and
  replacement evidence and `workers_reaped: true`, then the separate cleanup
  record. Progress and failure stages go to standard error. For the offline
  process and timeout controls run `python testing/test_owner_processes.py`.
- For managed query Stop and per-result Close, use the same preparation
  and run `./start.sh --test-adapters --owners 5 --controls` separately.
  Choose at least three processes to separate query, polling and Stop.
  This reuses admission and process replacement, with a dedicated workload.
  Require exit zero, a passed `owner-controls` report with the selected
  cohorts, a replaced owner, joined workers and a separate cleanup record.
  The ordinary owner suite and its deadlines are unchanged.
- For the offline viewer drill, run
  `node --test --test-reporter=tap testing/schemer-drill.test.js`.
- For query plan normalization, run `node --test testing/query-plan.test.js`.
  Record this standalone result separately from the Artisan captures.
- Artisan requires the launcher's isolated instance and lease. When the
  plan selects it, `./start.sh --prepare-artisan --base origin/main` runs
  the whole selection, including any selected adapter or drill checks.
  Count those checks once and avoid running them separately.

Direct checks cover only their own scope. Run the full selection when the
change warrants it. Follow `prepare` in order for those suites.

For an Artisan run, use `npm ci` in the current worktree to install
dependencies from its `package-lock.json`. Then run
`./node_modules/.bin/playwright install chromium` for the matching Chromium
build. Do this before the first UI run and whenever the lockfile changes.

| Selected suites | How to run |
| --- | --- |
| None | `./ci.sh` and `npm test` run only static checks. |
| Drill only | Run `./ci.sh` with Node.js 20 or later. No package install or app instance is needed. |
| Adapters, with or without drill | Run `./start.sh --prepare-adapters` to warm missing or stale fixture images, then `./ci.sh`. |
| Artisan, with or without drill | Run `./start.sh --prepare-artisan --base origin/main`. It prepares a fresh isolated HTTPS instance and runs `./ci.sh` under its lease. |
| Artisan and adapters, with or without drill | Warm the adapter images first, then run the Artisan command. It checks adapter readiness before preparing the instance. |

Use the same base for planning and execution. Preparation precedes the CI
timer and may require network access. In a linked checkout without a local
`.venv`, set `SCHEMII_CI_PYTHON` to the project environment's Python executable.
Each CI run must finish in **under 60 seconds**, including teardown. The runner
fails at 55 seconds and the shell guard stops it at 58 seconds. Missing images
or a missing or stale UI lease fail the selected check. Use the preparation
commands in the plan to recover.

Python, SQL, migrations, dependency and fixture changes select the shared
adapter suite. Each registered engine must report the same 40–60 distinct
cases and per-case timings with no skips. The launcher provides disposable
PostgreSQL and managed SQLite fixtures.

The paired, metric, managed-file, recovery, assistant and owner suites each have a
27-second runner limit. The shared edit case covers a denied unclaimed
write, a durable save, replay and a stale edit.
The paired review and apply cases check SQLite grants, reject unsafe
cascades, replay approved rebuilds and imports, and verify that a conflict
rolls back the entire batch.

The assistant command uses a scripted provider with disposable PostgreSQL
metadata and a writable SQLite copy. It checks catalog visibility and
recovery from a revision conflict before the write starts. It rejects
invalid approval, confirms the exact rebuild and checks the saved rows and
receipt. After access is revoked, the chat must hide the working-copy
details. Record this run separately from the shared CI count.

The managed-file command registers each mounted file twice and grants a
reader access to one profile in disposable PostgreSQL metadata. A
competing startup must be refused while the original app stays ready.
After shutdown, one fresh process checks all mounted providers concurrently
using separate sessions. It checks the picker, saved diagram, model, saved
measure, dashboard impact review and update, sharing, drill and export.
The shared adapter suite exercises the same reviewed update on all engines
and owns the additional numeric input and alternative-root cases.
The restart changes grants in the active session and checks that the
second profile cannot unlock the first profile's saved work. Record this
run separately. It adds no cases to the shared CI count.

The recovery command uses two fresh disposable fixtures. It checks
overlapping saves, lost receipts after commit and interrupted approvals.
After restart, a second profile must stay blocked on the original file
while recovery proceeds on an isolated copy. It also checks upgrades from
0053 receipts with deleted profiles and 0061 grants. Record the run and
teardown separately. It contributes no cases to the shared CI count.

Web assets, frontend registration, document handling and the Artisan sweep
select a single UI run. It checks 13 views at both 1440 and 390 pixels,
including saved role grants, a working design review and an estimated query
plan for a read-only snapshot. The rebuild check expands both definitions,
tests the acknowledgement and cancels before execution. The import check
corrects a column mapping, previews typed values and commits one row.

The launcher retires the instance before the next check. Inspect all 26
captures in the private Artisan evidence directory it prints. If cleanup is
uncertain, keep the ownership records and investigate before running again.

Schemer changes, shared JavaScript under Schemoo or common web assets,
`package.json`, the drill test and the `schemer-cache` template select
`drill`. After any launcher suites, Node runs one offline viewer drill case.
It checks access and source changes, denial and recovery. Empty files and
skipped cases fail. With 40 cases per engine, all three suites report
107 executions across PostgreSQL, SQLite, the UI and the viewer drill.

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

On success or failure, `.schemii/local-ci/run-*/receipt.json` records the
revision, dirty flag, comparison base, timings, step outcomes and test inventory
privately for Insights. For selected suites, check the source fingerprint,
actual case and view counts, and verified cleanup. Steps after a failure are
`not_run`. The receipt provides no deployment or release acceptance.

Keep disposable examples under ignored `.schemii/`. Exercise the affected
operation and its most important failure or recovery case.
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

For a user-facing change, reuse current workflow evidence where applicable.
Otherwise, start the app through [the launcher](../README.md) and exercise
the affected workflow in an [isolated QA lane](../testing/harness/README.md).
Use an owned fixture. Keep a short record of the revision, action, outcome and
elapsed time. Report anything you could not exercise. Keep credentials, logs,
screenshots and data private.

The previous automated suite and its CI recipes are available at
[4a43e4c1](https://github.com/LandMineDevelopment/schemii/tree/4a43e4c17cfeda07a16042fa8450111214e4a821).
The quick check emits no release receipt. GitHub Actions is disabled.
