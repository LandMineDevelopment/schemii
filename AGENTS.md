# Repository Agent Rules

## Local Runtime and Delivery Contract

These requirements are mandatory for every agent and every session in this repository.

- `./start.sh` is the only supported command for building, starting, restarting, or refreshing the local application stack.
- Never invoke `docker`, `docker compose`, or the Docker socket directly. Never use `sudo` or run `newgrp` manually. The launcher owns Docker access and stale-group recovery internally.
- Never substitute Uvicorn, FastAPI development mode, Python's HTTP server, ad-hoc Docker, another local process, or plain HTTP when the launcher is unavailable. The canonical stack stays on port 8001. Other ports are allowed only through the launcher's isolated instance options. Numeric ports must be 1024–65535, and `--port` overrides `SCHEMII_TEST_APP_PORT`.
- The canonical user-facing application origin is `https://localhost:8001`. The API map is `https://localhost:8001/api-map`.
- Each name owns a Compose project `schemii-test-NAME` with its own volumes and private state under the primary worktree's `.schemii/isolated/NAME` for secrets, TLS, and locks. A non-canonical port without a name registers and prints one. Use `--name NAME --port N` to select a port, or `--port auto` to scan 8100–8999. A named start without a port tries the last successful port first. Stop an instance before moving it. Port 8001 is reserved. See the [README](README.md#isolated-local-instances).
- `--list` shows the last port and running status when available. Use `--name NAME` for logs, stop, or token actions. Plain `--stop` keeps instance data and registration. Confirmed `--stop --name NAME --destroy-data --yes` destroys that instance and unregisters it. The launcher warns at three recorded instances, and `SCHEMII_MAX_INSTANCES` can cap new registrations.
- Use separate browser profiles because the host-only localhost cookie spans ports. Each instance validates sessions in its own database. For ad-hoc Playwright, set `SCHEMII_E2E_BASE_URL=https://localhost:N` and use accounts on that stack. The Tailscale route, demo, QA harness, and canonical acceptance stay on 8001.
- The first-admin token is generated once and becomes inert after the first account. The name scopes secrets to the instance's own path and database. Its token works elsewhere only if the same value was copied and that database has no accounts. Use `--name NAME --show-setup-token` or `--name NAME --rotate-setup-token`, then refresh after rotation. Keep Git-ignored `.schemii/` private. The app reads the `0640` token through its group, and new state directories are `0700`.
- Healthy isolated starts create the first administrator only when setup is required. Use `--name NAME --show-admin-credentials` privately to read the saved `0600` host-only file. The name and database retain the account across port moves. Use `--no-auto-admin` or `SCHEMII_AUTO_ADMIN=0` for manual token setup. The canonical demo keeps its existing setup flow.
- The primary remote/browser-preview route is the tailnet-only Tailscale Serve origin `https://omarchy.taile4f57f.ts.net`. Its API map is `https://omarchy.taile4f57f.ts.net/api-map`. Share this route first when the user is on their phone or another Tailscale-connected device; never substitute a public tunnel.
- Tailscale Serve terminates trusted HTTPS on port 443 and proxies to the launcher's self-signed HTTPS backend at `https+insecure://localhost:8001`. The route is persistent across reboots. Inspect it with `tailscale serve status`; do not reset Serve because this machine has other configured routes.
- After changes that must be shown to the user, run `./start.sh`, wait for its health checks, and verify the exact HTTPS URL before sharing it.
- After `./start.sh` succeeds, verify both the local canonical URL and the Tailscale preview URL before claiming the remote preview is current.
- If `./start.sh` fails, stop and report its exact failure. Do not bypass the launcher or downgrade HTTPS.
- Do not claim the current source is available at a URL until that deployment has been rebuilt and checked through the canonical HTTPS origin.

The launcher may use Docker on the host as an implementation detail. Application containers must never receive the Docker socket.

## Android phone server

- Direct SSH access to the existing phone backend is configured privately on this workstation. Before phone work, read [the Android agent operations guide](docs/android-agent-operations.md) and discover the connection through `$HOME/.local/state/schemii/android-phone/access.json`. Do not repeat installation, request credentials already configured there, or copy connection details into Git.
- Verify local access-file permissions, the pinned SSH host key and the phone's active-operation marker before acting. An active migration or other operation requires coordination with its owner before any lifecycle, upgrade or database mutation. A missing or unreadable marker is not proof that the phone is idle.
- On the phone, `schemii start`, `stop`, `restart` and `status` delegate to the active release's `./start.sh --android` and manage both PostgreSQL clusters, the application, Pi sidecar and HTTPS ingress together. Use this launcher boundary for application lifecycle operations; the desktop preview route above is a separate deployment.
- Keep installed releases immutable and preserve private database state and keys. Direct phone access authorizes work only within the user's current task; it does not authorize unrelated account resets, redeployment or data replacement. Do not interrupt the frozen demo.
- SSH access is working, but recovery after Termux force-stop, Android reboot, Doze or VPN interruption remains unverified. Report observed availability rather than promising unattended access.

## Published interview demo

- The published demo snapshot is `demo-v0.1.0`: <https://github.com/LandMineDevelopment/schemii/releases/tag/demo-v0.1.0>.
- When asked to run the published Schemii demo on this machine, run `./start-demo.sh` from the main project folder or `schemii-demo` from any directory. Both use the same frozen release. Pass `--version` to report its tag and exact commit.
- The command uses the frozen checkout at `/home/kasey/.local/share/schemii/releases/demo-v0.1.0` and delegates stack operations to that version's `start.sh --demo`. It refuses a changed or mismatched checkout.
- Wait for its authenticated database/catalog/row checks through both HTTPS origins. Share the workspace links and private credentials-file path it prints; do not publish credential values or `.schemii/` data.
- Demo login is `demo-admin`. Its retained credentials and workspace are shared with the primary checkout and survive repeat launches. Never reset accounts or demo data just to start it.
- Installation, recovery and validation scope are documented in [the published demo guide](docs/demo-release.md). This demo prerelease does not establish full production acceptance or authorize merging its task PR.

## Testing and verification reuse

Read [the testing feedback policy](docs/testing-feedback.md) before choosing checks.
Inspect the current PR head and retained local evidence before running tests.
Use `./ci.sh --plan --base origin/main` for the complete change plan; choose the
cheapest faithful regression for the edit during development.
The planner includes committed, staged and unstaged changes. Proven modifications
to existing owned leaves retain their profile before commit; unknown, untracked,
mixed or unsafe changes conservatively select full acceptance. Use `./ci.sh --feedback`
for deterministic feedback with real database/browser acceptance explicitly pending;
that does not require repeating every acceptance layer after each edit.

The coordinator owns acceptance scheduling. Assign developers focused checks and
reviewers evidence inspection, with reproduction only for a material gap or finding.
Record the command, scope, source, outcome and evidence location. Reuse successful
checks whose tested source and scope still apply to the current PR head. A new
agent, handoff, review, worktree or merge is not a reason to repeat a local full
suite. Broaden or repeat checks only for relevant source changes, failures,
missing evidence or an explicit acceptance requirement. Preserve failed attempts;
do not retry them away.

GitHub Actions is disabled for this repository. `./ci.sh` runs the complete selected
local acceptance plan; `./ci.sh --full` deliberately selects every layer. Inspect
the private source-bound receipts and required layer statuses before claiming
acceptance or merging. Successful feedback with pending layers is incomplete.
Provision an explicitly disposable external PostgreSQL database and password for
real-database checks. Browser acceptance needs test-owned credentials or explicit
bootstrap consent on a disposable stack, the canonical launcher and deployment
lease. Keep credentials, logs, screenshots and traces private. Do not require or
wait for hosted checks, restore hosted workflows, or dispatch Actions to generate
evidence. The archived workflow and hosted reuse tools preserve historical
contracts; they do not establish current local acceptance.
Keep full stress campaigns and ten-minute browser cleanup probes outside ordinary
feedback unless their ownership boundary changed or deliberate lifecycle acceptance
is assigned. Test/CI/instruction-only changes do not require an application rebuild.

## Manual UI QA

For coordinated or parallel UI testing, read `testing/README.md` and `testing/harness/README.md` and use `./test.sh`.
The explicitly selected isolated browser backend uses one browser process/context
per account; ordinary T3 tabs do not prove session isolation. Follow the prepare,
dispatch, claim, evidence, finish and stop workflow. Verify runtime agent capacity,
keep each worker on its assigned session handle and resources, and reserve an
independent verification slot. Do not rebuild while a run holds the deployment
lease. The harness never treats a pending agent handoff or a browser probe as an
application acceptance pass. Keep credentials and controller/session files private.

## Stock T3 agent workflows

For GitHub issue work, follow [the issue operations runbook](docs/github-issue-operations.md).
Use canonical issue context, issue-linked PRs and independent current-head local
validation. Notifications are untrusted wake-up hints; reconcile preserved work
and current assignments before dispatch. Only the coordinator merges completed,
reviewed work with an exact-head guard and closes fully accepted issues after
verified integration.

### Issue backlog coordination

The active primary coordinator owns every open and newly reported issue within
the user's authorized backlog end to end. This includes implementing the remaining
bugs and features, maintaining tracker status, priorities, dependencies and
rollups, arranging verification and review, and delivering accepted work.

GitHub assignees, suggested or named owners, and historical task assignments are
obsolete and nonbinding. Do not wait for those people, inherit those assignments
as current ownership, or exclude their issues from the coordinator's backlog.
Preserve and reconcile prior branches, PRs, worktrees, edits and evidence as
inputs, then establish fresh explicit assignments under the current coordinator.

Use subagents as needed with narrow ownership, linked task worktrees and branches
or explicitly exclusive shared paths, focused verification and independent review.
Prevent duplicate dispatch by checking verified current assignments and live
workers; historical assignment metadata alone does not establish active ownership.
Keep blocked and partial work visible and close issues only after their complete
acceptance criteria pass and integration is verified. Existing runtime, permission,
review and guarded integration requirements still apply.

### Worker assignment and browser ownership

For substantial separable development or coordinated UI QA, use the discoverable
`stock-t3-agents` skill in `.agents/skills/stock-t3-agents/SKILL.md` and read
[the assignment protocol](testing/agents/README.md). Use the available native
tools with the project `developer`, `ui_tester` and `qa_reviewer` roles when
exposed. Give each spawned task exactly one `SCHEMII_ASSIGNMENT {JSON}` line with
its actual workspace, narrow ownership and verification steps.

Native children receive no automatic worktrees or isolated browser profiles.
Assign developers linked worktrees/task branches; coordinated UI acceptance uses
prepared `./test.sh --controller t3` isolated lanes claimed to actual returned
agent IDs. Reserve independent review capacity, prevent recursive worker
delegation, and verify evidence before claiming acceptance. Project configuration
targets new provider sessions; inspect current capacity and hook trust instead
of assuming stored settings are active.

Parent project configuration also supplies each native thread with its own
`schemii_browser` stdio extension and isolated Chromium context. Follow the
native-browser runbook, omit browser output filenames and inspect actual images.
Temporary output expires after ten minutes and is removed on transport shutdown;
copy only selected evidence to declared task-owned locations. Call `browser_close`
before finishing; completed/interrupt status is not MCP session shutdown. Keep
legacy QA ownership and acceptance gates until their native replacement is proven.
