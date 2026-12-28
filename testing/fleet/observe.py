"""Run on the private database network. No credentials for migration or target data."""

from contextlib import ExitStack
from time import monotonic, sleep

from report import (
    EVIDENCE,
    STAGES,
    await_record,
    check,
    emit,
    fingerprint,
    fleet,
    metadata,
    run,
    save,
    stage,
    surviving,
)


def require_full(error):
    # The libpq startup path can omit SQLSTATE. Reject unrelated failures.
    check(
        error.sqlstate == "53300"
        or (
            error.sqlstate is None
            and 'too many connections for role "schemii_metadata_ordinary"'
            in str(error)
        ),
        "unexpected_postgres_failure",
    )


def saturate():
    import psycopg
    from schemii.common.metadata.capacity import MetadataBudget

    stage("ordinary-pressure")
    limit = MetadataBudget().ordinary
    await_record(EVIDENCE, "begin", seconds=60)
    with metadata("control") as control:
        control.autocommit = True
        with ExitStack() as clients:
            # Keep one real session per ordinary slot. A worker may have checked
            # out a slot just before the barrier, so let that session finish.
            pids = []
            deadline = monotonic() + 6
            while len(pids) < limit:
                try:
                    session = clients.enter_context(metadata("ordinary"))
                    pids.append(session.info.backend_pid)
                except psycopg.OperationalError as error:
                    require_full(error)
                    check(monotonic() < deadline, "ordinary_slots_occupied")
                    sleep(0.03)
            try:
                clients.enter_context(metadata("ordinary"))
            except psycopg.OperationalError as error:
                require_full(error)
            else:
                raise RuntimeError("ordinary limit was not enforced")
            slots = control.execute(
                """SELECT count(*) AS sockets FROM pg_stat_activity
                    WHERE datname=current_database() AND usename='schemii_metadata_ordinary' AND pid=ANY(%s)""",
                (pids,),
            ).fetchone()
            check(slots["sockets"] == limit, "socket_count")
            save(EVIDENCE, "held", dict(ordinary=limit))
            await_record(EVIDENCE, "release", seconds=12)
        with metadata("ordinary") as recovered:
            check(
                recovered.execute("SELECT 1 AS n").fetchone()["n"] == 1,
                "checkout_after_release",
            )
    save(EVIDENCE, "freed", dict(ordinary=limit))
    emit(sockets=limit, overflowRefused=True, controlAvailable=True)


def members(db, config, phase):
    wanted = surviving(config["apps"], phase)
    rows = db.execute(
        """
        SELECT route_id,service_id,incarnation,roles FROM metadata.app_members
        WHERE state='ready' AND epoch=%s AND expires_at>clock_timestamp()
        AND 'api'=ANY(roles)
    """,
        (config["epoch"],),
    ).fetchall()
    by_route = {str(row["route_id"]): row for row in rows}
    check(set(by_route) == {a["route_id"] for a in wanted}, "app_cohort")
    for app in wanted:
        row = by_route[app["route_id"]]
        check(
            str(row["service_id"]) == app["service_id"]
            and set(row["roles"]) == set(app["roles"]),
            "service_contract",
        )
    current = {
        key: fingerprint(row["incarnation"].hex) for key, row in by_route.items()
    }
    if phase == "ready":
        save(EVIDENCE, "first-members", current)
    else:
        before = await_record(EVIDENCE, "first-members")
        for key, digest in current.items():
            replaced = (
                phase == "restored" and len(wanted) > 1 and key == wanted[0]["route_id"]
            )
            check((before[key] != digest) == replaced, "wrong_incarnation")
    return by_route[wanted[-1]["route_id"]]


def publications(db, config, owner):
    ref = (owner["route_id"], owner["incarnation"], config["epoch"])
    rows = db.execute(
        """
        SELECT s.resource_id, o.generation, o.route_id,o.incarnation,o.epoch
          FROM metadata.immutable_sources s JOIN metadata.immutable_offers o
            ON o.source=s.source AND o.generation=s.generation
         WHERE s.deployment_id=%s
    """,
        (config["deployment_id"],),
    ).fetchall()
    expected = {
        (config[k][name], config[k]["generation"])
        for k, name in (("snapshot", "snapshotId"), ("duckdb", "resourceId"))
    }
    check(
        len(rows) == 2
        and {(r["resource_id"], r["generation"]) for r in rows} == expected,
        "publication_version",
    )
    check(
        all((r["route_id"], r["incarnation"], r["epoch"]) == ref for r in rows),
        "publication_owner",
    )
    stores = db.execute(
        """
        SELECT r.writable_id,c.route_id,c.incarnation,c.epoch,c.authority
          FROM metadata.store_custody c JOIN metadata.store_resources r USING(authority)
         WHERE c.state='serving' AND c.deployment_id=%s
    """,
        (config["deployment_id"],),
    ).fetchall()
    check(
        len(stores) == 1
        and stores[0]["writable_id"] == config["working"]["writableId"]
        and str(stores[0]["authority"]) == config["apps"][-1]["store_authority"]
        and tuple(stores[0][k] for k in ("route_id", "incarnation", "epoch")) == ref,
        "custody",
    )


def receipts(db, phase, owner):
    observed = await_record(EVIDENCE, "transport-" + phase)
    wanted = observed["reports"]
    saved = await_record(EVIDENCE, "records")
    expected = set()
    for kind in ("snapshot", "working", "duckdb"):
        model = saved["models"][kind]["id"]
        dash = saved["dashboards"][kind]["id"]
        expected.update({("query.stream", model, None), ("tile.run", dash, "detail")})
        if phase == "ready":
            expected.update(
                {("dashboard.create", model, None), ("dashboard.update", model, dash)}
            )
    rows = db.execute(
        """
        SELECT r.reservation,r.route_id,r.incarnation,i.purpose,i.resource_id,i.item_id
          FROM metadata.owner_routes r JOIN metadata.owner_intents i USING(operation,actor)
         WHERE i.actor=%s AND i.purpose IN ('query.stream','tile.run','dashboard.create','dashboard.update')
           AND r.consumed_at IS NOT NULL AND i.dispatched_at IS NOT NULL
    """,
        (saved["actor"],),
    ).fetchall()
    matched = [r for r in rows if fingerprint(r["reservation"].hex) in wanted]
    check(len(matched) == len(set(wanted)) == 6, "report_dispatches")
    if phase == "ready":
        matched += [r for r in rows if r["purpose"].startswith("dashboard.")]
    check(
        len(matched) == len(expected)
        and {(r["purpose"], r["resource_id"], r["item_id"]) for r in matched}
        == expected,
        "wrong_saved_resource",
    )
    check(
        all(
            (r["route_id"], r["incarnation"])
            == (owner["route_id"], owner["incarnation"])
            for r in matched
        ),
        "wrong_report_owner",
    )
    if phase == "ready":
        controls = db.execute("""
            SELECT id FROM metadata.query_controls
             WHERE action LIKE 'POST /api/v1/schemer/dashboards/%/tiles/detail/export'
               AND runtime_id IS NOT NULL AND generation IS NOT NULL AND outcome='confirmed'
               AND requested_at<=observed_at AND observed_at<=finished_at
        """).fetchall()
        check(
            observed["stops"]
            and set(observed["stops"]) == {fingerprint(c["id"]) for c in controls},
            "stop_receipts",
        )
    return len(wanted)


def inspect(phase):
    config = fleet()
    stage("inspect-" + phase)
    with metadata("control") as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = db.execute("""SELECT deployment_id,epoch,policy_version,key_version FROM metadata.deployment
            WHERE singleton AND profile='cluster' AND phase='open'""").fetchone()
        check(
            row and all(str(v) == str(config[k]) for k, v in row.items()),
            "deployment_contract",
        )
        owner = members(db, config, phase)
        publications(db, config, owner)
        count = receipts(db, phase, owner)
        grants = db.execute("""SELECT count(*) AS n FROM metadata.permit_grants
            WHERE lane IN ('target','monitor','report','report-export','retained')""").fetchone()
        check(grants["n"] == 0, "leaked_operation")
    emit(
        serving=len(surviving(config["apps"], phase)),
        immutable=2,
        stores=1,
        routedReports=count,
        liveGrants=0,
    )


def main(action, phase=None):
    if action == "saturate" and phase is None:
        saturate()
    else:
        check(action == "check" and phase in STAGES, "invalid_phase")
        inspect(phase)


if __name__ == "__main__":
    run(main)
