"""Named rehearsal through the launcher's trusted HTTPS listeners only."""

import json
from pathlib import Path
from secrets import token_hex
from urllib.parse import urlencode

from listener import Client, dispatch, pressure, transfer
from report import (
    ADMIN,
    AUTHOR,
    STAGES,
    await_record,
    check,
    emit,
    fingerprint,
    fleet,
    run,
    save,
    stage,
    surviving,
)

CAPS = ["schemii:access", "schemoo:access", "schemer:access", "schemer:author"]
FILES = ("snapshot", "working", "duckdb")
FIELDS = [dict(table="data", column=key) for key in ("id", "title")]


def register(client, config, analyst, author):
    stage("discover-published-files")
    snapshots = client.api("GET", "/admin/schemii-snapshots/available")["snapshots"]
    working = client.api("GET", "/admin/schemii-working-copies/available")[
        "workingCopies"
    ]
    check(
        len(snapshots) == len(working) == 1
        and config["snapshot"].items() <= snapshots[0].items()
        and config["working"].items() <= working[0].items(),
        "inventory",
    )
    profiles = {}
    for kind in FILES:
        stage("register-" + kind)
        body = config[kind]
        key = body.get("snapshotId") or body.get("resourceId") or body["writableId"]
        item = (
            None
            if kind == "working"
            else f"{body.get('backend', '')}:{body['generation']}"
        )
        profile = client.routed("admin.register", key, item, data=body, status=201)
        check(body.items() <= profile.items(), "registration_mismatch")
        profiles[kind] = profile
    stage("register-server")
    profiles["postgres"] = client.api(
        "POST",
        "/admin/schemii-connections",
        dict(
            name="Transfers",
            host="demo-postgres",
            database="analytics",
            username="analyst",
            password=analyst,
            sslMode="disable",
        ),
        status=201,
    )
    stage("authorize-author")
    for kind in FILES:
        client.routed("admin.grant", profiles[kind]["id"], status=204)
    grants = [
        dict(
            owner_id=p["ownerId"],
            connection_id=p["id"],
            allow_authoring=True,
            allow_analytics=k in FILES,
        )
        for k, p in profiles.items()
    ]
    actor = client.api(
        "POST",
        "/admin/accounts",
        dict(
            **author,
            display_name="Fleet author",
            direct_access=dict(capabilities=CAPS, connections=grants),
        ),
        status=201,
    )["id"]
    return dict(actor=actor, profiles={k: p["id"] for k, p in profiles.items()})


def discovery(client, records):
    stage("authorized-discovery")
    observed = []
    for product in ("schemii", "schemoo", "schemer"):
        observed.append(token_hex(16))
        result = client.api(
            "GET", "/connections/discovery?product=" + product, trace=observed[-1]
        )
        items = result["connections"]
        check(
            result["actorId"] == records["actor"]
            and all(row["available"] for row in items)
            and sorted(row["profile"]["id"] for row in items)
            == sorted(records["profiles"].values()),
            "granted_inventory",
        )
    return observed


def create_model(client, kind, key):
    stage("save-model-" + kind)
    direct = kind == "postgres"
    namespace = "public" if direct else "main"
    table = "transfers" if direct else "notes"
    if direct:
        client.select("model.catalog", key, namespace, direct=True)
        catalog = client.api(
            "GET",
            "/schemoo/catalog?"
            + urlencode(dict(connection_id=key, namespace=namespace)),
        )
    else:
        catalog = client.routed("model.catalog", key, namespace)
    check(
        catalog["connectionId"] == key
        and catalog["namespace"] == namespace
        and any(
            t["name"] == table and [c["name"] for c in t["columns"]] == ["id", "title"]
            for t in catalog["tables"]
        ),
        "wrong_catalog",
    )
    body = dict(
        name="Fleet " + kind,
        connectionId=key,
        namespace=namespace,
        database=catalog["database"],
        sourceToken=catalog["sourceToken"],
        catalogFingerprint=catalog["fingerprint"],
        definition=dict(
            root="data", nodes=[dict(id="data", table=table, label="Data")]
        ),
        explore=dict(fields=FIELDS),
    )
    if direct:
        client.select("model.create", key, direct=True)
        model = client.api("POST", "/schemoo/models", body, status=201)
    else:
        model = client.routed("model.create", key, data=body, status=201)
    return {k: model[k] for k in ("id", "revision")}


def dashboard(client, kind, model):
    stage("save-dashboard-" + kind)
    key = model["id"]
    tile = dict(id="detail", kind="detail", title="Details", detailFields=FIELDS)
    body = dict(
        name="Fleet " + kind, modelId=key, modelRevision=model["revision"], tiles=[tile]
    )
    if kind == "postgres":
        client.select("dashboard.create", key, direct=True)
        saved = client.api("POST", "/schemer/dashboards", body, status=201)
    else:
        saved = client.routed("dashboard.create", key, data=body, status=201)
        updated = client.routed(
            "dashboard.update",
            key,
            saved["id"],
            data=dict(
                body,
                expectedRevision=saved["revision"],
                tiles=[dict(tile, title="Notes")],
            ),
        )
        check(
            updated["id"] == saved["id"]
            and updated["revision"] == saved["revision"] + 1
            and updated["tiles"][0]["title"] == "Notes",
            "stale_dashboard",
        )
        saved = updated
    return {k: saved[k] for k in ("id", "revision")}


def check_rows(data, tile):
    events = [json.loads(line) for line in data.splitlines()]
    types = [e["type"] for e in events]
    expected = ["start", "execution", "rows", "complete", "end"]
    if types != expected:
        # No response text, tile names, grant IDs or custom server diagnostics.
        known = {
            "report_access_revoked", "report_connection_changed", "report_stream_failed",
            "report_query_failed", "report_capacity_exceeded", "report_delivery_limit",
            "report_cancelled", "metadata_capacity_exceeded", "metadata_storage_unavailable",
            "working_busy", "working_cancelled", "working_timeout", "working_unavailable",
            "postgres_console_cancelled", "console_result_replay_required",
            "console_execution_failed", "console_connection_revoked",
            "console_result_expired", "console_result_closed", "report_source_changed",
        }
        emit(
            frames=[t if t in expected or t == "error" else "other" for t in types[:8]],
            codes=[
                e["code"] if e.get("code") in known else "other"
                for e in events[:8] if e["type"] == "error"
            ],
        )
        check(False, "report_protocol")
    start, execution, page, done, _ = events
    check(
        not start["tileErrors"]
        and execution["executionId"]
        and page["tileId"] == done["tileId"] == tile
        and done["rowCount"] == 2
        and not done["limitReached"]
        and done["snapshotAt"] == start["snapshotAt"]
        and sorted(page["rows"]) == [[1, "Welcome"], [2, "Café"]],
        "report_rows",
    )


def reports(client, records, traces, n):
    reservations = []
    for kind in FILES:
        model = records["models"][kind]
        dash = records["dashboards"][kind]
        query = dict(
            modelId=model["id"],
            expectedRevision=model["revision"],
            explore=dict(fields=FIELDS),
        )
        for purpose, key, item, body in (
            ("query.stream", model["id"], None, query),
            ("tile.run", dash["id"], "detail", dict(expectedRevision=dash["revision"])),
        ):
            stage(kind + "-" + purpose)
            receipt = client.select(purpose, key, item)
            marker = token_hex(16)
            with client.request(
                "POST", dispatch(receipt), body, listener=-1, trace=marker
            ) as response:
                check_rows(response.read(1024**2), item or "report")
            traces.append(marker)
            reservations.append(fingerprint(receipt))
    observed = client.backends(*traces, split=len(traces) - len(reservations))
    check(len(set(observed[-len(reservations) :])) == 1, "different_file_owners")
    check(n == 1 or len(set(observed)) > 1, "no_remote_discovery")
    emit(
        files=len(FILES),
        rows=2 * len(reservations),
        ingresses=len(client.origins),
        remote=n > 1,
    )
    return reservations


def main(phase, folder):
    check(phase in STAGES, "invalid_phase")
    root = Path(folder)
    config = fleet(root / "fleet.json")
    origins = surviving(config["origins"], phase)
    n = len(surviving(config["apps"], phase))
    client = Client(root, origins)
    stage("listeners-" + phase)
    for index in range(len(origins)):
        ready = client.api("GET", "/readiness", listener=index)
        check(ready["ready"] and ready["persistence"] == "durable", "ingress_readiness")
    secrets = root / "secrets"
    author = dict(
        username=AUTHOR, password=(secrets / "author_password").read_text().strip()
    )
    if phase == "ready":
        stage("first-login")
        client.login(
            dict(
                username=ADMIN,
                password=(secrets / "admin_password").read_text().strip(),
            )
        )
        pressure(client)
        records = register(
            client, config, (secrets / "analyst").read_text().strip(), author
        )
        client.api("POST", "/auth/logout")
    else:
        records = await_record(client.evidence, "records")
    stage("author-session")
    check(client.login(author) == records["actor"], "author_identity")
    traces = discovery(client, records)
    if phase == "ready":
        models = records["models"] = {
            k: create_model(client, k, v) for k, v in records["profiles"].items()
        }
        records["dashboards"] = {k: dashboard(client, k, v) for k, v in models.items()}
        save(client.evidence, "records", records)
    received = reports(client, records, traces, n)
    stops = (
        transfer(client, records["dashboards"]["postgres"], n)
        if phase == "ready"
        else []
    )
    client.api("POST", "/auth/logout")
    save(client.evidence, "transport-" + phase, dict(reports=received, stops=stops))
    emit(requests=client.calls, apps=n, listeners=len(origins), phase=phase)


if __name__ == "__main__":
    run(main)
