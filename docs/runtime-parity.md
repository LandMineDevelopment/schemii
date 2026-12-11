# Compose runtime contract

[The runtime contract](../dev/runtime-contract.json) records the service inventory,
defaults, resource limits and dependency identities for the stack launched by
`./start.sh`. Run the source check from the repository root with the project
Python environment.

```bash
python scripts/check_runtime_parity.py
python -m pytest -q tests/test_runtime_parity.py
```

The full local CI plan runs the checker first. The DevOps importer recognizes
the same command as `runtime-parity`. A passing source check reports
`live_acceptance: pending`. It needs no running services, database or credentials.
The tests mutate disposable copies of the actual build and deployment files.

## What the check covers

- **Startup.** Compose starts private metadata and demo PostgreSQL services.
  The application depends on successful metadata bootstrap and target seeding.
  Seeding depends on the demo bootstrap. Both the application image and HTTPS
  ingress probe `/api/v1/readiness`. The application also waits for the Pi sidecar's
  authenticated health check.
- **Database access.** Bootstrap scripts create and update restricted login roles.
  The application connects with its metadata role and excludes the metadata
  endpoint from query targets. Each PostgreSQL server allows 100 connections.
  The metadata pool uses at most 16, with at least eight connections reserved
  for recovery in the contract. Target admission is separate.
- **Build.** The Python 3.12 image builds a wheel with the SQL migrations and
  web assets for all three products and their common package. The checker
  compares the Python constraints, Node and Pi package lock, dependency input
  hashes, and image identities for Python, Node, PostgreSQL and nginx.
  PostgreSQL 17 uses Alpine's musl libc. Matching locale names on other systems
  do not guarantee identical sort order.

The checker compares checked-in defaults. Review any deployment overrides
separately.

| Budget | Compose default |
| --- | --- |
| Target SQL connections | 20 total, 4 per identity |
| Console live read sessions | 12 |
| AI turns | 4 total, 2 per user |
| Tile preview | 10,000 rows, 8 MiB |
| Dashboard preview | 50,000 rows, 32 MiB |
| Preview stream and export deadlines | 120 and 900 seconds respectively |

## Build identity and private state

The application image includes `/usr/share/schemii/runtime-build.json` with
source hashes, the contract and the source commit. A modified checkout adds
`+dirty`. Unavailable Git identity is recorded as `unknown`. The builder hashes
both `start.sh` and the isolated instance helper it sources, `dev/instances.sh`.
Both Pi services build from `ai/prototype/Dockerfile`. The Pi image carries
the same source revision label, and the application manifest covers the
sidecar source and dependency inputs. Installed Python versions are in
`/usr/share/schemii/runtime-installed.json`.

The build context excludes `archive/` and generated `*.egg-info` directories.
The staging test compares the checkout and builder file hashes so an editable
Python install leaves the source inventory unchanged.

Keep private directories, credentials, keys, logs, caches, databases and backups
out of the build context and manifest. The checker compares the manifest's inputs
and source roots with the contract and verifies recursive exclusions in
`.dockerignore`. The [recovery bundle](recovery.md) has a separate inventory.
It includes the metadata dump, identity, key probe and original secrets.
**Back up target databases separately.** Their rows are outside the bundle.

## Updating the stack

1. Update the contract alongside changes to Compose defaults, service
   dependencies, startup probes, package data or backup contents.
2. When dependencies change, review the constraints, locks and image digests.
   Recompute the SHA-256 of each changed file listed in `dependency_inputs`.
3. Add a mutation test for the changed boundary. Run the source checks above
   and inspect `./ci.sh --plan --base <integration-branch>`.
4. Coordinate the selected deployment checks on owned disposable fixtures.
   Use only the launcher for stack operations. The [authenticated API smoke](runtime-api-smoke.md)
   requires an explicit origin and a private, test-owned fixture. Keep evidence for
   PostgreSQL, served HTTPS, browser behavior and backup recovery separate.
