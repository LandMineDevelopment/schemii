# Compose runtime contract

[The runtime contract](../dev/runtime-contract.json) records the service inventory,
defaults, resource limits and dependency identities for the stack launched by
`./start.sh`. Run the source check from the repository root with the project
Python environment.

```bash
python scripts/check_runtime_parity.py
```

Use this check when changing runtime inputs. A passing source check reports
`live_acceptance: pending`. It needs no running services, database or credentials.

## What the check covers

- **Startup.** Compose starts private metadata and demo PostgreSQL services.
  The application depends on successful metadata bootstrap and target seeding.
  Seeding depends on the demo bootstrap. Both the application image and HTTPS
  ingress probe `/api/v1/readiness`. The application also waits for the Pi sidecar's
  authenticated health check.
- **Default serving ownership.** The ASGI lifespan holds one dedicated PostgreSQL
  session from migration through worker shutdown. Start one server per
  metadata database. Drain it before replacing it. Another server fails
  before migration or recovery. If the session is lost, readiness closes
  and workers stop. A failed owner needs a process restart. Importing the
  app or building helper services never runs startup recovery.
- **Database access.** Bootstrap scripts create and update restricted login roles.
  The application connects with its metadata role and excludes the metadata
  endpoint from query targets. Each PostgreSQL server allows 100 connections.
  Single mode allows 16 ordinary connections, two readiness probes and one
  dedicated serving session. Migration and startup recovery stay on that
  exact session. The server budget preserves at least eight further slots
  for recovery. Target admission is separate.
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

## Opting into a governed deployment

The default launch remains a single server. Leave `SCHEMII_SERVING_PROFILE`,
`SCHEMII_FLEET_CONFIG`, `SCHEMII_PI_DIRECTORY` and `SCHEMII_PRIVATE_REHEARSAL`
unset. Use a governed profile only after rehearsing the exact release, target
placements, role limits, ingress and drain on disposable resources. A
profile needs operator-managed discovery, secret delivery, isolation and
positive stop evidence. The local launcher does not provision a production
network or replicate storage.

Use the same packaged app on every member. Provision PostgreSQL and the first
administrator through the operator before admitting servers. Set
`SCHEMII_DEPLOYMENT_MODE=authenticated`, `SCHEMII_AUTH_ENABLED=1`,
`SCHEMII_DEVELOPER_INSPECTION=0`, `SCHEMII_STORAGE_MODE=postgresql` and an
explicit `SCHEMII_TRUSTED_ORIGINS` list. Distribute the same target policy,
admin configuration, setup-token and encryption-key mounts. Keep deployment
secrets and manifests read-only and private. Set `SCHEMII_TARGET_EGRESS_MODE`
and `SCHEMII_ALLOWED_TARGET_HOSTS` according to the approved network policy.
Restrict target traffic at the network boundary too.

Set `SCHEMII_SERVING_PROFILE` to exactly `single` or `cluster`. Point
`SCHEMII_FLEET_CONFIG` to an absolute path on this member. Every launch
checks the deployment ID and epoch, the build's protocol suite and packaged
migration history, and the policy and key versions against the open metadata
gate. The two version strings are operator-issued labels. Bind them to
reviewed inputs and verify the actual mounts at delivery. Never relabel an
old policy or mismatched key. A file change cannot transition the database.

* A governed `single` server uses the restricted `schemii_metadata_single`
  login and the existing single-server Pi endpoint. Omit the Pi directory.
  Include **only** the first four fields below in its JSON, at the current
  epoch. It holds the exclusive serving session and requires an installed
  schema. Removing the manifest cannot unlock local migrations.
* Each `cluster` member needs a distinct private document. This example
  configures a network-only worker with no local files.

```json
{
  "deployment_id": "ea7d4999-bbbe-42cf-a072-f14f34ce92c3",
  "epoch": 2,
  "policy_version": "analytics-7",
  "key_version": "k-4",
  "service_id": "cac1f9e9-7a09-4b22-a20f-1bbdeaa8827c",
  "route_id": "bf365dde-37b4-442e-a4ce-4c607f5384a3",
  "roles": ["api", "bulk", "capacity"],
  "store_authority": null,
  "immutable": [],
  "discovery": {
    "owner": "node-bf365dde37b4442ea4ce4c607f5384a3.members.example.net",
    "ingress": "edge.members.example.net"
  }
}
```

Issue fresh service and route UUIDs to add an app. There is no peer index,
fixed count, or capacity divided by member count. Each app carries `api` and
`bulk`. Set `console.bulk_workers` to zero on submit-only members. Add the
`capacity` role on one or more API members for confirmed slot reconciliation.
Give `custody` only to the member holding a working store. The operator
supplies eligibility. Every boot receives a new incarnation. Route traffic
only after `/api/v1/readiness` succeeds and the private membership matches.
Treat a lost lease as withdrawal and terminate the affected process.

### Shared metadata and workload capacity

Use one direct, dedicated metadata server. Set `SCHEMII_METADATA_DSN` to
the ordinary endpoint and `SCHEMII_METADATA_PASSWORD_FILE` to
`/run/secrets/metadata_ordinary` on members. Mount passwords under
`/run/secrets/metadata_<lane>` for ordinary, control, readiness and recovery.
Reserve the migration login and its file exclusively for the operator.
Do not expose app credentials to ingress or Pi. Keep the single-server
login separate and offline throughout cluster operation. PostgreSQL enforces
CONNECTION LIMIT across processes and databases, including idle and draining
sessions. Local ceilings can vary and never increase the shared cap.
Cluster authentication reads close instead of parking sockets.

| Role suffix after `schemii_metadata_` | Shared reference limit |
| --- | ---: |
| ordinary | 64 |
| control (handoff, Stop) | 8 |
| readiness | 4 |
| migration (pinned session) | 1 |
| recovery (including membership) | 8 |

The reference limits total 85. Keep eight additional administrative slots
and account separately for PostgreSQL's own reserved slots, three by default.
Check every login against the actual role and database limits. A lower limit
requires draining excess sessions before changing the contract together.
Do not share the endpoint with unrelated login traffic. The owners fixture
uses smaller ordinary and control limits to reach saturation quickly.

This contract requires a trusted direct endpoint, an explicit database and
credentials scoped to each lane. A transaction or statement pool cannot keep
a session pin across commits. Other pools and multi-host fallback are not
admitted either. Supply each service name, address and pool alias with its
listening port to the target policy, including aliases not used for login.
Set `SCHEMII_METADATA_TARGET_HOST_ALIASES` for same-port aliases. In the
cluster document use `"endpoint_aliases": [["db.internal", 6432]]` for
additional endpoints to exclude. Block alternate endpoints on the network
in every profile. An unlisted DNS alias cannot be inferred from a DSN.

To resize, put the same optional `metadata_budget` object in each member
manifest. Keys are the five suffixes above and `administrative` (default 8).
Keep migration at 1 and recovery at least 8. Match the live role limits,
database limit and reserved slots before allowing new traffic. Account
separately for singleton, administrator and maintenance sessions. The active profile alone should have access to its serving login.

Provision permit policies for `target`, `monitor`, `retained`, `report`,
`report-export`, `bulk` and `ai-turn`. The lower of eligible local workers,
available shared permits and provider limits bounds useful concurrency.
Only reviewed queued work may start unattended. Interrupted work needs an
explicit resume. Preserve receipts and require positive outcome evidence
before replay. Shrinking a quota lets existing holders finish.

### Files, Pi and release changes

* For each immutable offer add `{"backend":"…","profileVersion":1,"resourceId":"…","generation":1}`
  to `immutable` using the actual provider's verified identity. The local
  inventory must match. Route only to a verified copy of the same edition.
  A missing local resource may leave just that operation unavailable.
* For an exclusive store set `store_authority` to its assigned UUID. Mount
  the entire pinned inventory and verified backups on its sole owner. Drain
  all work and confirm native release and the durable detached assignment
  before transferring. On reattachment include `previous` with the prior
  `generation`, `epoch`, `route_id` and `incarnation`. Require the same
  physical store, file identities and backup domain. If release was lost,
  require externally proven physical exclusion and recorded fencing of the
  exact assignment. A stale lease, copied directory, unresolved receipt or
  missing backup cannot authorize reassignment. Keep quarantine intact.
* Point `SCHEMII_PI_DIRECTORY` at a read-only directory. Replace `routes.json`
  atomically on the host. It maps each canonical runtime UUID to its own
  private HTTPS origin with no path. Install the CA in the app, restrict
  the TLS terminator to the private network and leave
  `SCHEMII_PI_PROTOTYPE_URL` unset. Pi receives its route ID, local capacity
  and the shared Pi password file. A runtime can join without changing app
  membership. An empty map leaves AI unavailable. For removal use the
  runtime's one-way drain (SIGUSR2), keep the exact route live and confirm
  the same route and boot, draining and quiescence via authenticated
  `GET /runtime`. Reconcile its durable work before retiring it. A new boot
  cannot continue an earlier sign-in or turn.
* Follow [cluster withdrawal and upgrade recovery](recovery.md#cluster-withdrawal-and-upgrade-recovery)
  for shutdown, rolling replacement and profile changes. Hold the same
  release through single → cluster → single and advance the epoch on each
  change. Confirm process termination, detached custody and release of
  durable work before applying. Return only where all needed stores can be
  mounted and their receipts preserved. Use a separate maintenance window
  for incompatible migrations. A live socket cannot move between processes.

Before rollout compare a single app and several at matched load. Change
one constrained resource per run. Record request counts, throughput,
latency percentiles, target saturation, metadata sessions and lock waits,
Stop acknowledgement, first row, drain time and cleanup. Verify useful
concurrency with headroom and report what saturates first. Test removing a
member, a runtime and an ingress independently, preserving live owner routes.
Withhold activation on a failed check. Use the disposable operator exercise
to verify the exact profile change and return with a private TLS trust root,
for example `./start.sh --name profile-proof --port auto --rehearse 3 2 2 --operator`.
These counts exercise a join and replacement. Production membership has no
fixture size requirement.

## HTTPS origins

The launcher accepts localhost and 127.0.0.1 on the selected port. Only the
canonical deployment adds the tailnet preview. To serve another HTTPS name
through a trusted reverse proxy, set the same comma-separated list on every
launch, for example
`SCHEMII_PUBLIC_ORIGINS=https://reports.example.test,https://data.example.test:9443`.
Use ASCII DNS names or IPv4 addresses with no paths, credentials or wildcards.
Default port 443 is equivalent to no port. Each other port is distinct.

The listener stays on loopback with its local certificate. The external proxy
must terminate HTTPS with a certificate for its public name, connect over
HTTPS to the local listener and preserve the original Host including any
non-default port. Adding a name does not publish a listener, create DNS,
change the certificate or grant database access.

The launcher generates the ingress map and application origins together.
Ingress rejects unlisted authorities, rebuilds forwarding headers and never
retries an upstream write. The application checks Host again, generates HTTPS
redirects and checks mutations against the same HTTPS origin. The private
loopback readiness probe is independent. Drain streams before replacing
ingress and the application together when changing names.

## Private operation routing

The default application has no routing runtime. Cluster ingress must
terminate HTTPS, enforce the exact public origins and preserve the original
authority, strip client routing headers, and forward ordinary requests,
durable Stop and status to ready members. Disable upstream replay. Keep
private authorization internal and route a dispatch only to its exact
authorized owner. Restrict app sockets to private ingress and local probes.

Use [the ingress configuration](../dev/ingress/nginx.conf) as the routing
reference. Supply the operator's TLS certificate, resolver and balanced
upstream. Map the internal resolver's validated 32-hex-digit
`X-Schemii-Owner` value to the operator's private owner name and port.
For the example above use `node-<hex>.members.example.net`. Hide that header
on public responses and keep `proxy_next_upstream off`.

Provide dedicated private DNS. The first label of `discovery.owner` ends
with the route UUID's 32 lowercase hex digits. Point the ingress resolver
at that exact alias. It must resolve to one local address. Publish every
listener's distinct source address at `discovery.ingress`. Only RFC 1918
IPv4 answers on isolated, operator-controlled networks are supported. Do
not share a source address with untrusted peers. Bring listeners up before
apps wait on discovery. The app verifies both names at admission, readiness
and handoff, using fresh lookups independent of request worker capacity.
Never point an alias at another ingress, a shared load balancer or a public host.
Keep it reachable through drain until the operation ends. The app uses the socket
peer and ignores forwarded identity.

A product first authorizes a request and records its opaque operation ID.
The same-origin reserve POST binds that ID to one actor and placement for 30
seconds. A dispatch POST carries the reservation ID in the URL and keeps all
control data in the body. Before forwarding it, nginx performs a bodyless,
private authorization check. The exact receiver rechecks session, permission,
generation and membership and consumes the reservation before reading the body.
An existing permit can continue during drain. There is no automatic replay,
redirection or cursor migration. On ambiguous delivery, check the operation's
durable status. A consumed reservation alone proves no target outcome.

## HTTPS socket budget

The shared Compose ingress stays at one nginx worker, 0.5 CPU and 128 MiB.
Its [3,072 connection slots](https://nginx.org/en/docs/ngx_core_module.html#worker_connections)
cover both ends of each active proxy request. Compose sets the ingress process's
soft and hard open-file limits to 4,096, leaving 1,024 descriptors above the
socket ceiling for logs, files and other process needs. This requires no host
limit change or additional capabilities.

For a sizing example, 2,048 idle client sockets plus 128 active report clients
and their 128 upstream sockets need 2,304 slots. The old 256-slot worker fell
2,048 short. The new worker leaves 768 slots for listeners, DNS, handshakes,
extra browser sockets and other traffic, including control requests. All traffic
shares those slots. Count each HTTP/1.1 connection separately. A browser loading
assets can open several, and the proxy keeps no idle backend pool.

The [report limit](https://nginx.org/en/docs/http/ngx_http_limit_conn_module.html#limit_conn)
keeps long requests within the old best-case ceiling of 128 proxy pairs. It
counts requests after headers are read, across all clients of the listener.
It covers Schemer queries, plans, dashboard context, selectors, executions and
tiles including exports. Opaque owner dispatches share that same listener
counter because the payload can contain a full report. Static files,
authentication, direct Stop and status requests, private resolution and
readiness stay independent. Excess long requests get an
uncached JSON 503 with `ingress_capacity_exceeded`, a request ID and
`Retry-After: 1`. The proxy does not replay them or replace application errors.
Application admission, metadata and target SQL limits remain independent.

Only the disposable rehearsal sets `SCHEMII_PRIVATE_REHEARSAL=1` and
uses built-in private aliases. Its network contains only the owned
apps and listeners. Ordinary requests use the private `schemii` alias.
Every app has one unique `schemii-route-<32 lowercase hex digits>` alias.
The app checks this address belongs to itself and verifies the exact current
`schemii-ingress` listeners at startup and during readiness and handoff.
Discovery uses a separate worker. DNS changes can require a fresh operation
after a refusal. A new incarnation cannot accept its predecessor's requests.
The dedicated POST dispatch suffix `/upload` keeps COPY streaming uncapped.
The owner must verify a matching upload ticket before consuming the body.
This private DNS trust boundary is specific to the disposable rehearsal.

Idle TLS sockets expire after 10 seconds. A connection serves at most 256
requests before recycling. These [reuse limits](https://nginx.org/en/docs/http/ngx_http_core_module.html#keepalive_requests)
allow short asset bursts without cutting off active streams. The 1 MiB TLS
session cache helps resumption, but full handshakes still consume CPU. Even
reserving 32 MiB for processes, shared zones, temporary storage and overhead
leaves only 32 KiB per slot on average at the ceiling. Actual usage needs
measurement. TLS state, request and kernel buffers and slow readers can
exhaust memory first.

Before quoting viewer capacity, [#135](https://github.com/LandMineDevelopment/schemii/issues/135)
must measure effective file limits, client and upstream sockets, TLS churn,
CPU throttling, cgroup memory, report rejections and control traffic during
authenticated dashboard loads. [#136](https://github.com/LandMineDevelopment/schemii/issues/136)
must establish sustainable rates and first failure with realistic browser
fan-out, first-row and completion latency, overload recovery and resource
drain under the [single-server measurement plan](single-server-capacity.md).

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
3. Check a temporary example for the changed boundary. Run the source checks above
   and inspect `./ci.sh --plan --base <integration-branch>`.
4. Coordinate the selected deployment checks on owned disposable fixtures.
   Use only the launcher for stack operations. The [authenticated API smoke](runtime-api-smoke.md)
   requires an explicit origin and a private, test-owned fixture. Keep evidence for
   PostgreSQL, served HTTPS, browser behavior and backup recovery separate.

## Private Pi membership rehearsal

The default stack keeps one authenticated sidecar and the current startup
dependency. Pool selection is enabled only in the isolated rehearsal. Each provider
operation records both boot identities and its operation ID before dispatch. The private listener has no
published port, metadata credentials or access to the public ingress.

- Give each listener a distinct canonical UUID in `SCHEMII_PI_ROUTE_ID`.
  Set `SCHEMII_PI_CAPACITY` to 1–1000 simultaneous turns and model refreshes
  combined (default 4). Sign-ins retain 32 slots per runtime with a
  shared per-actor ceiling of four pending logins. Use the
  existing private `SCHEMII_PI_PASSWORD_FILE` on both sides.
- Mount an operator-owned directory read-only on each app. Set
  `SCHEMII_PI_DIRECTORY` to the mount. Atomically replace `routes.json`
  inside that directory with a JSON object mapping route UUIDs to private
  HTTPS origins. Pin each origin to one listener. Terminate TLS on its own
  host with certificates trusted by the apps. Only the isolated same-host
  rehearsal accepts `http://schemii-pi-<route UUID without hyphens>:4097`
  on its dedicated network.
- Add a route after authenticated `GET /runtime` confirms protocol 2,
  route and fresh boot UUID. A probe advertises available slots and
  supported models. The listener enforces admission again on dispatch.
  Retain the selected route and boot for controls. Never retry ambiguous work
  on a new member.
- Signal the listener with `SIGUSR2` for a one-way drain. Keep the route
  until the same boot reports both `draining` and `quiescent`, and the app
  has reconciled outstanding operations. An unreachable or changed boot
  provides no evidence of completion.
- Verify the listener using `./start.sh --name NAME --port auto --test-ai-prototype`.
  Choose an unused name. The launcher retires the project on exit.
  The isolated Node suite exercises three private listeners with scripted
  providers over disposable Unix sockets. Verify selection separately with
  `PYTHONPATH=src .venv/bin/python -m unittest discover -s testing -p test_pi_pool.py`.


Protocol 2 issues one-use runtime reservations for sign-in, turn and refresh.
An unsubmitted reservation expires in 15 seconds. Stop can withdraw it before
dispatch or request cancellation of its exact active operation. A request
acknowledgement leaves capacity held until termination is confirmed. A lost
rotation stays fenced until reconnection. The control sweeper requires API
membership. Reconciliation of a blocked permit additionally requires capacity
membership. Keep the original boot reachable until all controls settle.

Use `./start.sh --test-adapters --owners 3 --pi` for the isolated metadata
exercise with scripted providers. It checks login after issuer replacement,
a third app stopping a turn, expiry, revocation, stale responses and runtime
replacement independently of the Node listener tests.
