# Schemii

The previous Schemii and Schemer implementation is preserved under [`archive/`](archive/) as a read-only reference from checkpoint `04a8fbb`.

New unified-backend and Schemii, Schemoo, and Schemer frontend architecture work belongs at the repository root. Archived code should remain unchanged unless an explicit archival correction is required.

The [September 29 project audit](docs/audits/2026-09-29-project-audit.md) provides the prioritized improvement baseline, reconciled backlog, development-history findings, verification results, and cleanup record.

## Scope

Schemii is a local, self-hosted workbench for PostgreSQL design and analytics, with optional read-only access to [managed SQLite snapshots](docs/sqlite-snapshots.md). Three products share the same installation.

- **Schemii** manages saved PostgreSQL connection profiles, editable schema designs, live catalog inspection, Console queries, and migration review. Its SQLite workspaces let readers inspect a schema, save a diagram layout, browse rows, run a bounded `SELECT` and export results as CSV. Readers can also [edit a personal SQLite design](docs/sqlite-snapshots.md#edit-and-export-a-personal-design) and download JSON or creation SQL. The snapshot stays read-only. SQLite migrations, models, dashboards and AI are unavailable.
- **Schemoo** defines durable semantic models over an explicit saved connection and schema, including relationships, derived fields, and required or optional model scopes.
- **Schemer** turns a Schemoo model into saved dashboards. Dashboard authors select the model scopes they expose; report users can activate those optional filters, explore streamed results, and drill into contributing rows cached in their browser.

All three products have an AI assistant with the same conversation, provider,
approval, and permission controls. Each assistant has its own product tools and
action settings. Schemer conversations belong to one dashboard. A dashboard
author can ask for saved dashboard changes; a view-only user can ask about the
dashboard and run permitted report reads through their assigned database role.
Assistant settings cannot add edit, export, or drill rights to a shared report.

The launcher runs an authenticated private deployment with local accounts, per-product roles, and role-managed PostgreSQL connections. It does not add public ingress. See [Accounts and database roles](docs/accounts-and-roles.md) for setup, permissions, and rollout scope. Query result rows are transient, while product configuration and encrypted connection credentials are stored in the private metadata database. Model publication, ETL, and materialization are separate concerns rather than implicit dashboard behavior.

## Installation

The Linux launcher needs Bash, Git, Docker Engine with the Compose plugin,
OpenSSL and `flock` (util-linux). The account that starts the stack needs
permission to use Docker.

- [Isolated instances](#isolated-local-instances) use `ss` (iproute2) for
  automatic port selection. Automatic administrator setup uses `curl` with
  HTTPS support and Python 3 (`python3`).
- Demo, backup and recovery commands require Python 3.10 or later on the host.
  Optional startup timing uses `python3`, and runtime observation receipts use Node.js.
- Local certificate trust for Chromium browsers uses `certutil` from
  `libnss3-tools`. Only the private tailnet preview route needs Tailscale.

```bash
git clone git@github.com:LandMineDevelopment/schemii.git
cd schemii
./start.sh
```

Open <https://localhost:8001/login> after the launcher reports healthy services. On first launch, use the setup token file printed by the launcher to create the administrator. `./start.sh` is the supported lifecycle command: it builds current source, starts or refreshes the stack, creates the local TLS certificate and private metadata secrets, and performs health checks. Do not run Compose directly or commit/copy `.schemii/`; it contains local TLS material, database secrets, and the encryption key required to read saved connection passwords.

For a Tailscale-connected device, use the configured private preview at <https://omarchy.taile4f57f.ts.net/>. It remains tailnet-only and is not a public deployment boundary.

## Published interview demo

The named demo snapshot is
[`demo-v0.1.0`](https://github.com/LandMineDevelopment/schemii/releases/tag/demo-v0.1.0).
From the main project folder, start that version with the shell script:

```bash
./start-demo.sh
```

On this machine, the equivalent command from any directory is:

```bash
schemii-demo
```

It prepares the complete backend, retained `demo-admin` login, populated bookstore
connection and imported workspace, then verifies real database access through both
HTTPS origins. `schemii-demo --version` reports the pinned commit. The
[published demo guide](docs/demo-release.md) records the frozen checkout,
installation steps, private login location and verification scope.

## Application structure

The application uses one composition root and an independent package for each product API. Schemii also owns its packaged, buildless frontend:

```text
src/schemii/
├── main.py
├── common/
│   ├── api/
│   ├── connections/
│   ├── metadata/
│   └── postgres/
├── schemii/
│   ├── frontend.py
│   ├── models.py
│   ├── routes.py
│   ├── web/
│   │   ├── index.html
│   │   └── assets/
│   └── workspaces/
├── schemoo/
│   ├── models.py
│   └── routes.py
└── schemer/
    ├── models.py
    └── routes.py
```

`main.py` constructs the FastAPI application, shared services, common routes, and three product routers. Each product package owns its product-specific API routes and Pydantic contracts. The same application serves the Schemii frontend at `/`, so browser requests use the active same-origin API without a separate frontend process or build step.

## Current API

The application API authenticates users and applies role permissions:

- `GET /api/v1/session` returns the authenticated principal. `/login`, `/account`, and `/admin` provide account setup, sign-in, password changes, and role management.
- `/api/v1/connections` manages personal PostgreSQL profiles and lists role-managed PostgreSQL profiles for the selected product. Only the profile owner can edit or delete one.
- `/api/v1/admin/schemii-snapshots` manages SQLite registrations. `/api/v1/connections/snapshots` lists granted profiles and `/api/v1/schemii/snapshot-workspaces` manages personal SQLite diagrams. Use `/{id}/design` under that last path to read and save a personal design, with `/export.json` and `/export.sql` beneath it for revision-specific downloads.
- `/api/v1/schemii/workspaces` manages each user's durable local and PostgreSQL-backed designs plus presentation preferences.
- `POST /api/v1/schemii/workspaces/postgres` opens the user's existing design for one exact saved connection and namespace, or imports it once from a bounded PostgreSQL catalog snapshot when none exists.
- `PATCH /api/v1/schemii/workspaces/{id}` renames the owner's saved workspace with a revision check, without renaming its PostgreSQL database/schema or changing its saved design.
- `/api/v1/schemii/workspaces/{id}/catalog` returns a live PostgreSQL catalog snapshot.
- `/schemoo` opens the durable semantic-model editor; `/api/v1/schemoo/models` manages owner-private models over an explicit saved connection and schema.
- `/schemer` opens saved, model-bound analytics dashboards; `/api/v1/schemer/dashboards` manages dashboard and tile configuration.
- `POST /api/v1/schemer/dashboards/{id}/executions/stream` streams dashboard results from one consistent database snapshot. Tile `/executions/stream` starts an individual refresh or drill-through; tile `/export` downloads a fresh full result as CSV.
- `/api/v1/common/query-executions/{id}` provides shared read-result paging, cancellation, release, and export without requiring a Schemii workspace.
- Interactive OpenAPI documentation is available at `/docs` to authenticated
  users with the `accounts:provision` capability. `/redoc` and `/openapi.json`
  use the same gate; ordinary signed-in product users without that capability
  receive `403`.

Schemoo stores current model rules, independently revisioned canvas layouts, and
Explore inputs in metadata—not query rows or copied credentials. Existing browser
prototype drafts are imported explicitly and left intact. See the
[Schemoo architecture and API guide](src/schemii/schemoo/README.md) for source-drift
handling, configuration limits, shared execution, and the remaining semantic-engine
limitations. Schemer uses the same model root, exposure, relationships, and scope rules.
Dashboards persist configuration only. Detail reports, aggregate reports, charts,
KPIs, and drill-through results stream in bounded batches immediately, without
waiting for scrolling. The browser caches the received rows until refresh and
shares each result between the dashboard card and expanded view. Scrollable row
views expose arriving results and show a loading indicator until streaming ends.
Preview row and byte limits bound each query; a shared browser budget also bounds
cached tiles and drill selections. Capped and interrupted results remain readable
and are explicitly marked incomplete.

Grouped tiles support **Time analysis** in the tile editor: select a date or timestamp
from the tile dimensions, choose day/week/month, an IANA time zone, and Monday or
Sunday week starts. Zoned timestamps use the chosen time zone; dates and timestamps
without a zone retain their calendar values. Null dates are excluded. Bucket labels
are their starting dates, and base-measure drill-through uses those same boundaries.

Previous-period and prior-year comparisons include the baseline, absolute change,
and percentage change (`100 × (current − baseline) / baseline`). They use the same
filtered data as the current values: excluded or missing baseline periods yield NULL,
as do percentages with a zero baseline. Missing periods are omitted; partial periods
are compared as available, without prorating. Prior-year days clamp February 29 to
February 28; prior-year weeks use the week containing the bucket start minus one year.

Running totals sum each period's measure chronologically, separately for each
combination of the other dimensions. For averages or distinct counts this is a sum
of period values, not a recomputed cumulative average or distinct count. These
calculations run over the complete filtered query before preview caps. Charts offer
a Show selector for values, changes, percentages, and running totals; aggregate
reports and CSV exports include every configured output. Only base measures drill
into a single period; computed outputs combine periods and are not drill targets.

The source connection stays open only while the stream executes and transfers
its bounded preview, and is released on completion, cap, cancellation, or failure.
Dashboard refreshes share one repeatable-read transaction; individual tile refreshes
and newly opened drill queries take new snapshots. Full CSV downloads execute a
fresh query and stream directly to a file without the browser preview cap; they
may differ from the cached preview. They still consume source capacity while
running. Existing shared admission limits bound concurrent source sessions, and
full capacity rejects new reads. A dashboard supports up to 20 tiles, or the
configured statement limit if lower. Model publishing, ETL and materialization
remain separate future work.

Schemer preview defaults are 10,000 rows and 8 MiB of serialized row data per
query, with a 50,000-row/32 MiB dashboard stream budget. Deployment environment overrides
are `SCHEMER_PREVIEW_ROWS`, `SCHEMER_PREVIEW_BYTES`, and
`SCHEMER_DASHBOARD_PREVIEW_ROWS`, and `SCHEMER_DASHBOARD_PREVIEW_BYTES`.
`SCHEMER_STREAM_SECONDS` defaults to 120
seconds and `SCHEMER_EXPORT_SECONDS` to 900 seconds. Browser cache limits also
account for parsed values and row overhead; a browser may stop retaining rows
before the server byte limit. These are preview/transfer limits, not promises
that joins or aggregates can execute without scanning their source data.

The packaged deployment uses authenticated mode and loopback HTTPS ingress. The
configured Tailscale Serve route remains tailnet-only. First-admin setup requires
the launcher-generated token; it preserves the existing prototype user's saved
objects and credential encryption identities. Subsequent users receive private
accounts and explicit role grants. Tests may still select the in-memory prototype
identity; durable deployments containing accounts refuse unauthenticated startup.


Connection profiles, workspaces, desired designs, import provenance, creation-time target identities, and presentation preferences survive application rebuilds and restarts in the deployment's private PostgreSQL volume. Passwords are accepted only by write models, represented as `SecretStr`, authenticated-encrypted before entering metadata PostgreSQL, omitted from profiles and errors, and decrypted only while opening the selected target. The persistent encryption key lives outside PostgreSQL under `.schemii/secrets`; losing that key makes stored passwords unrecoverable.

Each PostgreSQL profile targets exactly one host. TLS certificate and hostname verification (`verify-full`) is the default; weaker libpq SSL modes must be selected explicitly for environments that require them.

Both `internal-only` and authenticated `external` target modes admit PostgreSQL connection profiles only when their normalized host is listed in the operator-owned `SCHEMII_ALLOWED_TARGET_HOSTS` setting. The list contains operator-approved host identities, not user-entered patterns or inferred address ranges, and is checked when a profile is created, updated, and every time its credential is resolved for use. The metadata PostgreSQL identity is denied independently. Deployments must therefore control DNS for each allowed alias; an alternate alias or literal address is rejected unless the operator explicitly adds it.

A design workspace starts with a database-independent editable design or a new editable design imported from PostgreSQL. Targets cannot be attached, replaced, or detached after creation. A PostgreSQL import atomically records the catalog baseline, design revision, layout, provenance, and lossiness report, so existing local work cannot be overwritten. The saved connection's PostgreSQL grants—not a Schemii workspace mode—determine which database operations are permitted. Local designs can be exported as SQL for use outside Schemii. PostgreSQL workspaces inspect columns, constraints, relationships, indexes, triggers, functions, views, materialized views, enums, and domains from bounded PostgreSQL snapshots. Capabilities that remain planned are registered for review in the API map and return an explicit `501 planned_capability`.

A managed SQLite profile identifies one generation of an operator-provisioned dataset. Each reader's SQLite workspace saves the catalog and diagram layout in metadata. Live reads require access to that exact generation. See [Register a snapshot and grant access](docs/sqlite-snapshots.md#register-a-snapshot-and-grant-access).

## Schemii frontend

The frontend manages real connection profiles and workspaces, authors durable desired-schema objects, renders live catalog data, and saves presentation state through `/api/v1`. PostgreSQL catalogs can be copied into a newly created editable workspace from the workspace creation dialog. It does not fabricate rows or emulate unavailable server operations; unsupported actions open a capability-specific notice.

Shared frontend primitives used across product surfaces live in `src/schemii/common/web/assets`; Schemii-specific composition remains in `src/schemii/schemii/web/assets`. The shared layer owns reusable interaction and presentation contracts such as searchable selectors, sortable rows, query stories, buttons, icons, menus, tooltips, state panels, dialog chrome, and dock panes. Page modules own workflow-specific dialog lifecycles and product composition such as the schema canvas, catalog cards, API route stages, and response-contract rails.

Promote a frontend implementation into the shared UI layer when multiple real page consumers need the same contract or when one central implementation is required for accessibility or interaction correctness. Keep page-specific code local rather than adding speculative variants. Schemii and Schemoo share the HTTP client, DOM helpers, graph viewport, and result grid directly through `#common/*` imports. HTML import maps resolve that alias to `/assets/common/`; the Node package imports map resolves it to the same source files for tests. The common frontend installer owns that asset mount, independently of product frontends. Do not add product-owned copies or compatibility wrappers for these primitives.

Desired designs support durable schema authoring independently of a backing database. PostgreSQL-backed designs can be reviewed and applied through server-authoritative migration plans with drift detection, explicit conflict resolution, durable execution recovery, and PostgreSQL-enforced permissions. General SQL execution and the workspace assistant use separate server-authoritative contracts. Example restoration and application shutdown are deliberately excluded from the rewrite API.

Migration review blocks edits that change an existing routine's name, kind, input
argument types, or return type, and edits that rename a view or change its kind.
It also blocks incompatible parameter changes, including renamed inputs, changed
output fields, and removed defaults, even when the routine identity is unchanged.
These transitions need dependency-aware migrations that the planner does not yet
provide. Restore the original identity/return contract to apply other changes;
routine body edits and ordinary view query edits retain their replacement path.
Existing materialized-view alterations remain blocked pending preservation analysis.

`common/metadata/factory.py` selects its storage boundary from the required `SCHEMII_STORAGE_MODE`. The launcher always selects durable PostgreSQL; in-memory storage must be explicitly selected and remains available for isolated unit tests. Missing or incomplete durable configuration fails startup rather than falling back to process memory. Repository operations require an owner ID so persistent users, sessions, and additional product ownership can be added without changing product route contracts.

Start the local application stack with the repository launcher:

```bash
./start.sh
```

Then open <https://localhost:8001/>. [`start.sh`](start.sh) is the single Docker Compose startup boundary and runs Docker directly without `sudo`. If Docker group membership was added after the current shell started, the launcher refreshes only its own process through `newgrp docker`; otherwise it uses the current session unchanged. The application containers never receive the Docker socket. The script builds the current source, waits for all services to become healthy, and reports the resulting service state.

The launcher creates a persistent self-signed server certificate for `localhost` and `127.0.0.1` under ignored local state at `.schemii/tls`, plus database role secrets and a persistent credential-encryption key under `.schemii/secrets` in the primary Git worktree. Linked worktrees share the fixed Compose project and its database volumes, so they also use this single secret directory by default. An explicit `SCHEMII_SECRET_DIRECTORY` can select a different retained set when intentionally managing another stack or restoring one. All files are excluded from Git and the Docker build context. Back up the metadata database and `.schemii/secrets/metadata_encryption_key` together. Do not print or share any file in `.schemii/secrets`. HTTPS protects transport but does not add application authentication.

Chromium-family browsers on Linux can trust only this exact certificate, without granting it certificate-authority privileges, through the user's NSS database:

```bash
certutil -D -d "sql:$HOME/.pki/nssdb" -n "Schemii localhost (exact certificate)" 2>/dev/null || true
certutil -A -d "sql:$HOME/.pki/nssdb" -n "Schemii localhost (exact certificate)" -t "P,," -i .schemii/tls/localhost.crt
```

Restart the browser or T3Code after changing trust. Remove the exception with `certutil -D -d "sql:$HOME/.pki/nssdb" -n "Schemii localhost (exact certificate)"`. Other clients can either trust `.schemii/tls/localhost.crt` through their own certificate store or retain their normal self-signed-certificate warning.

Runtime configuration is grouped at the top of `start.sh` and may also be supplied through `SCHEMII_TEST_APP_PORT`, `SCHEMII_TEST_POSTGRES_DB`, `SCHEMII_TEST_POSTGRES_USER`, `SCHEMII_TEST_POSTGRES_PASSWORD`, `SCHEMII_STARTUP_TIMEOUT`, `SCHEMII_TLS_DIRECTORY`, `SCHEMII_TLS_CERTIFICATE_DAYS`, and `SCHEMII_SECRET_DIRECTORY`. `SCHEMII_ALLOWED_TARGET_HOSTS` is deployment-owned and must contain only PostgreSQL aliases reachable on the intended private target network. Database identity and password overrides are initialization inputs and must continue to match retained local state. The authenticated Compose deployment keeps ingress loopback-only; the configured Tailscale Serve route provides private remote access. See [the friends rollout guide](docs/friends-rollout.md) for account, role, and database onboarding.

Non-secret administrator policy is loaded once at startup from the absolute path in `SCHEMII_CONFIG_FILE`; the local stack mounts [`dev/schemii.toml`](dev/schemii.toml). The file owns process connection admission, bounded catalog materialization, operation timeouts, Console statement/session/memory policy, query-history and saved-query retention, migration review/lease timing, and per-user metadata resource limits. Invalid, unknown, or internally conflicting settings fail startup instead of being silently ignored. These are Schemii safety ceilings; PostgreSQL permissions and stricter database-side limits remain authoritative.

PostgreSQL Console query history stores only normalized SQL and its run timestamp. Result rows are never written to the metadata database or a Schemii filesystem spool. Interactive pages stay transient and full Console CSV downloads stream from PostgreSQL. [SQLite exports](docs/sqlite-snapshots.md#export-the-retained-rows) include only the retained rows. When a configured limit rejects an action or evicts a transient result session, Schemii returns an actionable error where a request is still active and writes a bounded `metadata.limit_events` record containing only the limit identity, configured and observed values, outcome, request identity, user/workspace context, and timestamp. SQL, credentials, parameters, and row data are deliberately absent from that journal.

## Workspace assistant

The local Compose stack includes one shared, private Pi inference sidecar,
authenticated with a server-held bearer secret. It has no published host port,
database access, shell tools or persistent chat storage. The browser talks only
to Schemii's same-origin API. Pi returns structured proposals; Schemii owns tool
validation, permissions, execution and user approval.

AI settings support ChatGPT Codex device sign-in and personal OpenAI API keys.
Administrators can store one encrypted, installation-owned OpenCode Zen key and
grant access by user, app, and exact database profile. Detached Schemii workspaces
have a separate grant. Zen rejects external inference with the public credential.
The assistant never silently substitutes a model. Conversations can switch models
between turns. Personal credentials are encrypted and owner-scoped, with
configurable inactivity expiration; the instance Zen key is encrypted separately
and is never committed to Git. See the
[AI runtime documentation](ai/prototype/README.md) for retention, provider privacy,
deployment limitations and sidecar tests. The current supported
deployment remains a single API process with authenticated, owner-scoped accounts.

Each turn receives the current owner-scoped workspace, desired design, bounded chat
history, and—only when granted—a freshly inspected live catalog. Design proposals
cover the complete desired-design model and execute through the same revision and
integrity checks as direct edits. Structured browsing, history/reset, migration
planning/execution, and SQL use the same application services as the UI.
Migration review, apply, external-conflict choices, and uncertain-outcome
reconciliation have independent permissions. Conflict resolution updates metadata and requires
a fresh plan. Reconciliation checks transaction evidence without rerunning SQL;
its receipt can still report uncertainty or a newer-design synchronization conflict.
Each individual action supports Disabled, Ask per batch, or Automatic, including
create/update/delete for each design object type and separate undo/redo/reset.
The server derives design permissions from actual before/after effects, so a
whole-table replacement cannot bypass permissions on its columns or indexes.
All effects in a batch must be enabled; any Ask effect requires one review.
Existing capability JSON is normalized on read to equivalent action modes;
new settings save the complete bounded action map in the same metadata field.
Omitted actions in an explicit map are disabled. Catalog and result visibility
remain separate binary context-access switches. Preparing a
Console draft remains distinct from executing write SQL. Authorized write batches
use one transaction; uncertain commits are not retried. Migration submission is
not proof of completion: the assistant must inspect the execution receipt.
Related design calls save atomically in one revision. An exact mixed-service batch
can share one approval, but is sequential, stops on failure, and reports partial
completion; it is not a distributed transaction.

Assistant metadata stores conversations, SQL proposals, revision bindings, action
receipts, counts, and transient result identifiers. It never stores query result
rows. Rows shown in the assistant remain in the Console's bounded process memory.
The assistant can bundle labeled reads in one tool call, receive their results
together, and continue analyzing without another user message. Read approval
defaults on; approving or dismissing actions resumes the same question. Automatic
reads do not authorize schema edits or writes. “Analyze query results” separately
controls access to row values.

Earlier runs are referenced by chat-scoped IDs and timestamps. Retained results
can be compared; released results require rerunning saved SQL under the current
read permission and approval policy. Reruns explicitly warn that data may have
changed: they cannot reconstruct historical snapshots. Each query in a batch
uses its own read-only transaction. Result samples share a row/byte budget; use
SQL aggregation for complete comparisons. Row-backed answers remain transient.
Approval continuations store IDs only, never provider transcripts or rows, and
expire with their conversation history. Batch size, tool rounds, active-workflow
time, and context budgets are controlled in [`dev/schemii.toml`](dev/schemii.toml).
At the tool-round limit, one final tools-disabled response summarizes the collected
evidence and identifies incomplete checks. It cannot execute more actions and still
obeys the workflow timeout, permission checks, and context/response memory limits.

Anonymous or free upstream models should be used only for non-confidential prototype
data because their providers may retain prompts. A production deployment should
select and authenticate an approved provider before sending schema or row context.

## Development checks

GitHub Actions is disabled. Run `./ci.sh` for a quick offline smoke check with
Python and Node. It checks runtime parity, workspace and model state, report
caching, JSON deltas and Python compilation. It needs no dependency install,
running application, browser or database. `./ci.sh --feedback` is equivalent.

```bash
./ci.sh --plan                  # Preview smoke and the nested change plan
./ci.sh --selected --plan       # Inspect the change plan directly
./ci.sh --selected --feedback   # Run its deterministic checks
./ci.sh --selected              # Run change-specific acceptance
./ci.sh --full                  # Run every acceptance layer
```

The coordinator schedules acceptance. `--selected` compares committed, staged
and unstaged changes against `origin/main` by default. Unknown or mixed ownership
selects full acceptance. With either `--selected` or `--full`, use `--plan` to
preview the commands or `--feedback` to run only the deterministic checks.
Smoke and feedback leave acceptance pending. Private receipts under
`.schemii/local-ci/run-*/receipt.json` retain the source fingerprint, comparison
base, selected profile, command timings and passed/failed/pending statuses, with
sanitized per-case timing evidence where supported. Review the receipt against
the current source before reusing it. A new agent, worktree, review or merge does
not require repeating evidence that still applies. There are no required hosted
checks or automatic artifact uploads.

The suite is split by the boundary it verifies. Use `npm test`,
`.venv/bin/python scripts/ci/python-tests.py` or focused `python -m pytest -q PATH`
for the changed invariant. Python tests use explicitly selected in-memory
repositories unless a test is in `tests/integration`. They should assert public
behavior, transaction outcomes,
and durable state transitions rather than source layout or fixed route counts.
Frontend module tests cover state and rendering contracts without requiring a
running server.

The incremental static-quality gate uses Ruff `0.16.9` and Mypy `2.3.1`, pinned
in the optional `quality` dependency group. Keep its environment separate from
the test tools, matching the former hosted quality job:

```bash
python3 -m venv .venv-quality
.venv-quality/bin/python -m pip install --constraint constraints.docker.txt --editable '.[quality]'
.venv-quality/bin/python scripts/check_python_quality.py origin/main
```

Ruff applies its configured lint rules and formatter to all new Python files and
the selected Schemoo join-type and Schemer time-analysis modules. Other modified
legacy Python files receive only undefined or unbound-name checks; they are not
reformatted wholesale. Mypy requires complete function signatures in the two
selected modules and checks their function bodies. This explicit boundary keeps
new files in lint and format checks while type coverage expands without forcing
unrelated changes across the older codebase. The static layer uses
`.venv-quality/bin/python` when present. `SCHEMII_CI_QUALITY_PYTHON` selects
a prepared quality interpreter elsewhere. Install the project into that environment from
the checkout being checked: reusing another checkout's editable installation
changes Mypy's imported module graph.
The local plan supplies its comparison
base to this script. An unavailable base fails clearly instead of silently skipping
quality checks. See [the testing policy](docs/testing-feedback.md) and
[developer setup](testing/README.md) for required layers and evidence reuse.

Real PostgreSQL integration tests require a disposable, externally reachable
database and are enabled explicitly. Provision this test database separately;
the local launcher intentionally keeps its databases private. Never use user data
or the launcher's metadata database. Plans that include integration require
[both disposable database endpoints](testing/README.md#deterministic-developer-feedback).
This direct pytest example supplies only the metadata pair. Skipped checks
leave the corresponding database behavior unverified.

```bash
SCHEMII_TEST_METADATA_DSN='host=127.0.0.1 port=5432 dbname=schemii_test user=postgres' \
SCHEMII_TEST_METADATA_PASSWORD='replace-with-test-password' \
  .venv/bin/python -m pytest -q tests/integration
```

Assembled browser tests exercise desktop Chromium and a touch-enabled mobile
viewport against the same Compose stack. The Playwright name `android-chromium`
identifies the mobile browser profile and preserves continuity with past results.
Schedule these tests after manual QA releases its deployment lease, using an
owned test account and fixtures.

```bash
./start.sh
npm run test:e2e
```

For an already configured installation, provide explicit test credentials with
`SCHEMII_E2E_USERNAME` / `SCHEMII_E2E_PASSWORD`, or point
`SCHEMII_E2E_CREDENTIALS_FILE` at a private mode-0600 JSON file containing
`username` and `password` (a nested `admin` object is also accepted). Browser tests
never claim or reset an existing administrator. First-admin setup is allowed only
with the explicit bootstrap flag and a fresh installation. Session state is stored
under ignored, private `artifacts/playwright-auth/` and must remain private.

To verify Schemer against a connected real provider, run the opt-in smoke test
after `./start.sh`. The admin test account needs an active ChatGPT Codex connection.
The test selects a currently available model, creates a disposable report, checks
that `get_dashboard` succeeds and the answer names its saved tile, then removes
the chat and report fixtures:

```bash
SCHEMII_LIVE_AI=1 SCHEMII_E2E_CREDENTIALS_FILE=/path/to/private-credentials.json \
  npx playwright test tests/e2e/schemer-ai-live.spec.js --project=desktop-chromium
```

Playwright keeps screenshots and traces only for failures under private `artifacts/`.
To initialize a fresh disposable local test stack, explicitly consent with
`SCHEMII_E2E_BOOTSTRAP=1`. This opt-in setup registers the launcher's bookstore,
migration-demo, and organization fixtures through the HTTPS API, creates missing
workspaces, and checks that their catalogs are reachable. It preserves existing
connections and designs. It is off by default because the complete suite exercises
shared settings and database contents. Use focused specs when testing against a
personal stack.
During browser acceptance, bootstrap without supplied credentials creates a
private credential file in the run directory and reuses it across every selected
shard. The receipt includes the relative filename for later explicit reuse
and excludes passwords. An existing populated installation still requires its owned
test credentials. Preserve the bootstrap credential file with that disposable
installation and exclude it from shared evidence.
Keep screenshots, traces, reports and credentials private. The former hosted
workflow is preserved only as a historical contract fixture in
[testing/ci/hosted-workflow.yml](testing/ci/hosted-workflow.yml); no executable
workflow remains under `.github/workflows/`.

## Seeded Docker test deployment

[`compose.test.yaml`](compose.test.yaml) runs the packaged Schemii application with two private PostgreSQL 17 services: a durable metadata control plane and an isolated demo target. The application authenticates to metadata with a dedicated non-superuser runtime role. The demo target uses a separate non-superuser role, while one-shot bootstrap jobs alone hold database initialization authority. `start.sh` is the supported startup command:

```bash
./start.sh
```

For a ready-to-present demo, run:

```bash
./start.sh --demo
```

This starts the complete HTTPS stack, prepares a dedicated `demo-admin` account
with access to all three products, and creates its saved **Schemii interview demo**
connection and imported **Bookstore demo** workspace. It verifies administrator login,
database connectivity, catalog access, and real bookstore rows through both the
local and Tailscale HTTPS origins before reporting ready. The output includes
direct workspace links and the path to a private credentials file.

Repeat the same command to resume the demo. Credentials are retained in the
primary checkout's `.schemii/demo/` directory across linked worktrees. Existing
demo designs and database rows are preserved. Changed, disabled, or conflicting
demo accounts and retargeted connections stop preparation with an error rather
than overwriting them. Use `SCHEMII_DEMO_STATE_DIRECTORY` only when intentionally
selecting a different private state directory. This mode does not enable or
configure an external AI provider; those connections remain account-managed.

Open <https://localhost:8001/> and create a connection with:

| Field | Value |
|---|---|
| Name | `Seeded test database` |
| Host | `postgres` |
| Port | `5432` |
| Database | `schemii_test` |
| Username | `schemii` |
| Password | `schemii-local-test` |
| SSL mode | `disable` |

Use namespace `bookstore` for the populated Mercury Books tutorial data. It includes nine tables, 500 orders, relationships, checks, JSONB, generated columns, indexes, a trigger, functions, four views, and a populated materialized view. Use `catalog_lab` to test partitioned tables, enum and domain-backed columns, a composite foreign key, a partial index, an exclusion constraint, a procedure, and populated and unpopulated materialized views.

List the saved demo test scenarios with:

```bash
./start.sh --list-demo-scenarios
```

Reset the isolated target database and only its launcher-owned connection,
workspace, design, baseline, layout, and history metadata with:

```bash
./start.sh --reset-demo baseline
```

The saved scenarios are `baseline`, `column-migrations`, `column-order`, `compatible-drift`,
`conflicting-drift`, `live-browser`, `sql-console`, `type-conversions`, and `undo-redo`. `live-browser` creates a
database-backed workspace with populated tables, joined views, and a materialized
view for testing search, row previews, and source-derived lineage.
`sql-console` opens a guided set of starter query tabs for cursor/selection
execution, Run all, pinned and paged results, saved-query history, and explicit
commit/rollback testing. `column-migrations` demonstrates a new
required column on an empty table alongside a safe widening on a populated
table. The reset output prints the new workspace URL. Each run records the
current Git commit (with `+dirty` when applicable) and a digest of its base and
alteration files in `schemii_fixture.fixture_state` inside the demo database.
`column-order` shows the independent saved app order for an empty and a
populated table, plus the optional reviewed PostgreSQL reconstruction choices.
This makes a reproduced state traceable to both code and fixture content.

`type-conversions` saves four narrowing changes. Open **Review migration** and
explicitly choose strict conversion for each column. Three pass; `note` refuses
to truncate `Reset baseline` to eight characters. A custom `left(note, 8)`
expression demonstrates an intentional transformation requiring destructive
confirmation. The integer default and unique key remain intact. Reset with
`./start.sh --reset-demo type-conversions` to repeat the exercise.

Type conversions use PostgreSQL to validate values at review time and recheck
strict preservation while holding table locks during execution. Custom expressions
currently support one source column, built-in scalar types, casts, arithmetic,
CASE, COALESCE/NULLIF, and common text/numeric functions. User routines, subqueries,
aggregates and array conversions remain explicitly unsupported. Validation retains
SQL and safe outcomes in the existing expiring plan; it never retains row values.

The former command remains a baseline alias:

```bash
./start.sh --reset-migration-demo
```

Neither PostgreSQL service has a published host port; both are reachable only on the private database network. Saved connection admission rejects the normalized metadata server identity, including its configured network aliases and every database on that server, so a target profile cannot point Schemii back at its control plane. A minimal, non-root Nginx sidecar publishes the loopback HTTPS port while the application remains on internal application and database networks. The application, ingress, and one-shot jobs run as non-root users; no service mounts or accesses the Docker socket; and both HTTP containers use read-only filesystems. The seeded target password is intentionally limited to this local test deployment and must not be used in production.

`./start.sh` is the only supported lifecycle boundary. It builds the candidate image before replacing the running HTTP services, then waits on dependency-aware readiness. `./start.sh --reset-demo` resets only the reserved demo target and its associated metadata; it does not erase general saved workspaces or the metadata volume. Full-volume deletion is intentionally not exposed as a routine launcher operation because it destroys saved designs, connection profiles, encrypted credentials, and history.

The seed records a fixture version and refuses to use a retained target volume with an older catalog shape. PostgreSQL initialization variables apply only when their data volume is first created. Keep the original database, username, and password values for retained state; the launcher rejects a conflicting explicit password instead of desynchronizing a mounted secret from the database role.

Set `SCHEMII_TEST_APP_PORT`, `SCHEMII_TEST_POSTGRES_DB`, `SCHEMII_TEST_POSTGRES_USER`, or `SCHEMII_TEST_POSTGRES_PASSWORD` before running `start.sh` to override the development defaults.

### Optional SQLite storage

Use [managed snapshots](docs/sqlite-snapshots.md) for read-only diagrams and
queries. Operators can also [provision a separate working copy](docs/sqlite-writable.md)
for writable storage checks. Each mount is opt-in on every start. Preparing a
working copy grants no user access and enables no live editing.

### Isolated local instances

```bash
./start.sh --name review --port 8123
./start.sh --port auto
./start.sh --list
./start.sh --name review --logs ingress
./start.sh --name review --stop
./start.sh --name review --port 9000
./start.sh --name review --stop --destroy-data --yes
```

The name identifies the instance. It starts with a lowercase letter and contains
1–21 lowercase letters, digits, or hyphens. A non-canonical start without a name
registers and prints a unique name such as `inst-1`. Use that name to run it again
or manage it. Each name owns a Compose project `schemii-test-NAME` with separate
images, networks, PostgreSQL volumes, TLS, secrets, and state in the primary
worktree's `.schemii/isolated/NAME`.

The port is chosen at launch. `--port N` (1024–65535) and `--port auto` take
precedence over `SCHEMII_TEST_APP_PORT`. Auto scans 8100–8999, skipping host
listeners and ports published by running Compose ingresses. A named start
without a port tries its last successful port if free, then scans. A running
instance can refresh on its current port. Stop it before moving it. Stopped
instances can share the same last port and keep their data when moved.
If `ss` is unavailable, specify a numeric port with `--port N`.
Port 8001 is reserved for the canonical stack, demo, Tailscale, and QA harness.
Recovery, AI test, and launcher receipt actions are also canonical-only.

`--list` shows each registration's last successful port and, when Docker is
reachable, its running status. `--stop`, `--logs SERVICE`, and token actions
select by name. Plain stop removes containers and keeps the instance's data,
network, TLS, secrets, and registration. Adding `--destroy-data --yes` removes
the named project's containers, networks, and ownership-checked database volumes,
then deletes its local state and unregisters the name. This also works for a
stopped instance. Starting that name again creates fresh state and accounts.

The self-signed certificate covers `localhost` and `127.0.0.1` at any port. Use
a separate browser profile for each instance. The host-only `schemii_session`
cookie spans localhost ports and can be overwritten by another instance.
Session validation still uses each instance's own database. For ad-hoc Playwright runs, pass
the selected numeric port as `SCHEMII_TEST_APP_PORT=N npx playwright test` and
use that instance's accounts. Playwright derives the HTTPS origin from the port.
An explicit `SCHEMII_E2E_BASE_URL` still takes precedence. Shell exports from the
launcher apply to its child processes.

Starting with three recorded instances, the launcher warns that each instance
runs a full stack. Set `SCHEMII_MAX_INSTANCES` to cap new registrations. Stopped and
failed starts still count. Default steady-service limits per instance are app
2 CPUs and 2 GiB, metadata PostgreSQL 1 CPU and 1 GiB, target PostgreSQL 2 CPUs and
2 GiB, ingress 0.5 CPU and 128 MiB, and Pi 1 CPU and 512 MiB.

#### First administrator setup

After a named isolated instance becomes healthy, the launcher creates the first
administrator, `admin`, if the database has no accounts. It saves the generated
password before submitting setup, so a later start can retry with the same
credentials. Existing accounts and the canonical demo are unaffected.

Both the status check and setup request connect to loopback over HTTPS and
verify `localhost` against the named instance's `tls/localhost.crt`. If the
status check fails verification, the launcher skips setup and warns without
printing the response. The instance stays running. Check the instance name
and port before retrying.

- Use `./start.sh --name review --show-admin-credentials` to print `username=...`
  and `password=...` to stdout. Run it privately.
- Use `./start.sh --name review --no-auto-admin` or
  `SCHEMII_AUTO_ADMIN=0 ./start.sh --name review` for manual setup. Then paste
  the setup token into the first-admin form at the instance's `/login` page.

The launcher prints only the path to the host-only
`secrets/instance_admin_credentials` file, which has mode `0600`. The name and
its database own the credentials, so moving the instance to another port keeps
the administrator. If you change the password in the app, the saved file still
contains the original generated value.

The launcher generates the setup token once and reuses it. The token is usable
while the database has zero accounts and becomes inert after first setup.

```bash
./start.sh --name review --show-setup-token
./start.sh --name review --rotate-setup-token
./start.sh --name review
```

Show writes only the saved value to stdout. Normal startup prints the file path,
and rotation keeps the value out of logs. The app reads the file at startup, so
refresh the instance after rotating. Existing accounts are unaffected.

A token from another instance can work only if the same value is configured there
and that instance still has zero accounts. Each instance generates its own value.
The instance name scopes every secret to its own storage path and database.
Moving the instance keeps its token. The token contains no port or origin binding.

New instance state directories have mode `0700`. Inside them, the secrets directory
is `0750` and the token stays `0640` so the non-root container can read its read-only
bind mount through the configured group. Keep the Git-ignored `.schemii/` directory
private and never copy or commit it.

### Multidimensional Schemer tiles

Bar and donut charts accept one or more dimensions. Bars cluster under the first
dimension, with the remaining dimensions shown as consistently colored series.
The Group by control changes the grouping in the current view without another
query; reorder dimensions in the editor to set the saved default. Calendar series
use readable period labels. Each complete combination forms a donut slice, and
donuts retain one measure. Line charts use the first dimension for the horizontal axis and
split remaining dimension combinations into independent series for each measure.
Move dimensions earlier or later in the tile editor to choose the axis. Missing
series values break the line rather than connecting different groups.

Aggregation reports retain one column per dimension, detail reports show raw
columns, and KPIs show a single ungrouped measure. Compatible chart type changes
preserve dimensions. Calendar grouping, comparisons and running totals apply
within the other dimension groups; put the calendar dimension first for a time
line. Chart marks drill through using the complete dimension combination and
selected base measure. Computed comparisons and totals do not drill through.

Existing dashboard create/update, tile plan, execution, stream, drill and export
routes carry the dimension arrays without new endpoints or storage migrations.
The 64-output-field limit and bounded chart previews still apply. Exports retain
all dimension columns; donut percentages describe only displayed groups when
results are partial.
