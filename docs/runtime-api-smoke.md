# Authenticated runtime API smoke

Run `python3 scripts/smoke-runtime-api.py` from a source checkout against an
**explicitly owned disposable deployment and test account**. Supply the exact
HTTPS origin. The smoke never starts a stack, discovers credentials, provisions
accounts or resets data. Keep the published `demo-v0.1.0` deployment untouched.
Use `./start.sh` and the applicable deployment lease to prepare an owned fixture.

This smoke reuses `testing/provision.py`'s request/login/logout boundary,
`dev/demo/prepare.py`'s private-file and no-redirect controls, and
`testing/load/fixture-spec.json`'s bounded Orders exploration. Existing
provisioning or browser fixture helpers can prepare the test-owned target,
connection and workspace; the report-author fixture helper in
`testing/provision.py` prepares a model and dashboard for a provisioned QA slot.
The target must have an `orders` table with an `id` column and at least one row.
The model must use the shared fixture's Orders definition and allow the bounded
exploration. Use a single test account with all three product capabilities plus
`schemer:author`; all supplied resources must belong to it and target the same
explicit database and namespace. Keep ordinary user accounts and retained
resources out of the fixture.

Prepare a private absolute-path JSON manifest (owned regular file, mode `0600`,
no symlinks, no more than 16 KiB). Populate identities from the fixture provisioner;
the following values are placeholders, not working credentials:

```json
{
  "format": "schemii-runtime-api-smoke-v1",
  "disposable": true,
  "origin": "https://owned-fixture.example",
  "credentials": {"username": "owned-smoke", "password": "TEST-OWNED-PASSWORD"},
  "user_id": "user_11111111111111111111111111111111",
  "connection_id": "pg_22222222222222222222222222222222",
  "workspace_id": "ws_33333333333333333333333333333333",
  "model_id": "model_44444444444444444444444444444444",
  "dashboard_id": "dashboard_55555555555555555555555555555555",
  "database": "disposable",
  "namespace": "owned"
}
```

```bash
python3 scripts/smoke-runtime-api.py \
  --origin https://owned-fixture.example \
  --fixture /private/owned-runtime-smoke.json --disposable
# For an owned local self-signed deployment, add its public CA certificate:
# --ca-file /private/owned-fixture-ca.crt
```

TLS verification is always enabled. HTTPS origins cannot contain credentials,
paths, queries or fragments. Redirects are rejected before forwarding a password
or session cookie. Each invocation has a fresh cookie jar. The manifest binds the
explicit disposable consent to the exact destination; no ambient environment
credentials or bootstrap token are read. Keep the manifest and any evidence
private, outside Git. Successful output includes the check scope and
`lifecycle_acceptance: pending`, without credentials, rows or server response bodies.

The smoke verifies durable PostgreSQL readiness, enabled authentication,
anonymous denial, login identity/capabilities, durable authenticated session,
owned target connection/test, Schemii workspace/catalog/seeded row access,
Schemoo catalog/model/plan and Schemer saved-dashboard ownership plus a bounded
report query. The report endpoint owns and releases its execution results. The
smoke creates no domain objects, does not edit source rows, and attempts logout
and anonymous-denial verification after every attempted login, including failures.
A logout failure fails the smoke; dispose/recover the owned fixture and preserve
private failure evidence rather than adopting any leftover session.

The synthetic tests in `tests/test_runtime_api_smoke.py` cover protocol,
ownership, prerequisite rejection and cleanup. For live HTTPS evidence, record
the source identity, origin, command and outcome privately. Backup and restore,
concurrency pressure, provider operation and browser acceptance require separate
checks. Consult the [Compose runtime contract](runtime-parity.md) and local CI plan.
