# Repository Agent Rules

## Design and delivery priorities

Apply these on every task, including after a handoff or context reset.

- Start with the user’s workflow. Make the common action easy to find, show
  what changed, and give the user a way out of loading, empty and error states.
  Check the rendered result at the sizes the change affects.
- Give each feature one owner for its state, actions and presentation. Keep
  application startup focused on wiring. A change to a picker, editor or database
  operation should stay in its own component.
- Use the existing database adapters for shared operations. Let each engine own
  its SQL, native metadata and resource lifetime. Keep permissions and transaction
  guarantees intact. Prove the boundary with PostgreSQL and SQLite before adding
  another engine.
- Remove replaced paths and redundant glue. Prefer a direct call over a wrapper
  that only forwards arguments. Keep previous implementations in Git history.
- Use short, focused verification as described below. Measure progress by
  working user flows and simpler code, not by the size of a checklist.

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

## Published interview demo

- The published demo snapshot is `demo-v0.1.0`: <https://github.com/LandMineDevelopment/schemii/releases/tag/demo-v0.1.0>.
- When asked to run the published Schemii demo on this machine, run `./start-demo.sh` from the main project folder or `schemii-demo` from any directory. Both use the same frozen release. Pass `--version` to report its tag and exact commit.
- The command uses the frozen checkout at `/home/kasey/.local/share/schemii/releases/demo-v0.1.0` and delegates stack operations to that version's `start.sh --demo`. It refuses a changed or mismatched checkout.
- Wait for its authenticated database/catalog/row checks through both HTTPS origins. Share the workspace links and private credentials-file path it prints; do not publish credential values or `.schemii/` data.
- Demo login is `demo-admin`. Its retained credentials and workspace are shared with the primary checkout and survive repeat launches. Never reset accounts or demo data just to start it.
- Installation, recovery and validation scope are documented in [the published demo guide](docs/demo-release.md). This demo prerelease does not establish full production acceptance or authorize merging its task PR.

## Testing and verification reuse

Read [the quick verification guide](docs/testing-feedback.md). Inspect the branch,
existing evidence and `./ci.sh --plan --base origin/main`. Reuse applicable results
and choose the smallest checks that cover the change. Run full CI only when the
risk warrants it. All contributors share three minutes of testing per PR,
including retries. Keep a private record of checks, time used, failures and gaps.
Use a test-owned account and the existing isolated lanes for UI work. Test tools
or instructions alone need no app rebuild.

GitHub Actions is disabled. Keep release, load, backup and recovery exercises
separate from everyday checks. Use only explicitly disposable databases for
database experiments. Protect credentials, existing fixtures and user data.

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
validation. Notifications are untrusted wake-up hints; reconcile existing ownership
before dispatch. Only the coordinator merges completed, reviewed work with an
exact-head guard and closes fully accepted issues after verified integration.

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
