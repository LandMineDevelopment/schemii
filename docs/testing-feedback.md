# Checking a change

Use one short check for the behavior you changed. Stop within three minutes.
If the check needs more time, narrow the example and record what remains unverified.

## During development

Run `./ci.sh --plan` to see the files and commands. Run `./ci.sh` or `npm test`
to check the diff, compile changed Python and check changed JavaScript and shell
syntax. Python application edits also load the app with in-memory metadata.
Use `--base REF` to choose a comparison branch. The default is `origin/main`.
The command includes local edits and untracked source files. It stops after
175 seconds. A timeout is a failed check.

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
