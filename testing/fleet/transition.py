"""Trusted, disposable operator proof. Only the migration service runs this."""

from dataclasses import replace
import json
import re
from uuid import UUID, uuid4

from report import (
    EVIDENCE,
    PACKAGES,
    await_record,
    check,
    contract_for,
    emit,
    fingerprint,
    fleet,
    metadata,
    run,
    save,
    stage,
)

_DIGEST = re.compile("[0-9a-f]{64}")


def stop_record(config, destination, record):
    """The launcher observes exits and validates ownership before publishing."""
    single = destination == "cluster"
    names = (
        ["app-single"] if single else [f"app-{i}" for i in range(len(config["apps"]))]
    )
    check(
        set(record) == {"deployment_id", "epoch", "proof", "stopped"}
        and record["deployment_id"] == config["deployment_id"]
        and type(record["epoch"]) is int
        and record["epoch"] == (1 if single else 2),
        "wrong_departure_epoch",
    )
    proof = UUID(record["proof"])
    check(proof.version == 4 and str(proof) == record["proof"], "wrong_departure_proof")
    rows = record["stopped"]
    check([row["name"] for row in rows] == names, "wrong_departure_set")
    for row in rows:
        check(
            set(row) == {"name", "container", "image", "status", "exit"}
            and _DIGEST.fullmatch(row["container"])
            and _DIGEST.fullmatch(row["image"])
            and row["status"] == "exited"
            and type(row["exit"]) is int
            and row["exit"] in (0, 143),
            "unproven_departure",
        )
    check(
        len({r["container"] for r in rows}) == len(names)
        and len({r["image"] for r in rows}) == 1,
        "ambiguous_departure",
    )
    return proof, fingerprint(json.dumps(record, sort_keys=True))


def roster(config, rows, *, retired):
    apps = config["apps"]
    check(len(rows) == len(apps), "unexpected_owner_count")
    members = {str(row["route_id"]): row for row in rows}
    boots = []
    for index, app in enumerate(apps):
        row = members.get(app["route_id"])
        check(row and str(row["service_id"]) == app["service_id"], "unexpected_owner")
        boot = fingerprint(row["incarnation"].hex)
        if retired:
            check(
                row["state"] == "retired"
                and row["observed"]
                and row["joined"]
                and await_record(EVIDENCE, f"withdraw-{index}.json", 0)
                == {"boot": boot},
                "retirement_unproven",
            )
        else:
            check(row["state"] == "draining" and row["live"], "drain_unavailable")
        boots.append(boot)
    return boots


def inspect(config, change, *, retired):
    # The singleton has no local mounts. Even a fully drained file owner is
    # insufficient if restoring this profile would strand a saved connection.
    with metadata("migration") as db:
        if retired:
            check(
                db.execute("""
                SELECT NOT EXISTS(SELECT FROM pg_stat_activity
                    WHERE datname=current_database() AND usename IN (
                     'schemii_metadata_ordinary','schemii_metadata_control',
                     'schemii_metadata_readiness','schemii_metadata_recovery',
                     'schemii_metadata_single')) AS stopped
            """).fetchone()["stopped"],
                "remaining_application_session",
            )
        if change.source == "single":
            return []
        check(
            db.execute("""
            SELECT NOT EXISTS(SELECT FROM metadata.postgres_connections
                WHERE num_nonnulls(resource_id,snapshot_id,writable_id)>0)
               AND NOT EXISTS(SELECT FROM schemii.snapshot_workspaces)
               AND NOT EXISTS(SELECT FROM schemii.working_reviews)
               AND NOT EXISTS(SELECT FROM schemii.working_outcomes) AS portable
        """).fetchone()["portable"],
            "requires_local_storage",
        )
        rows = db.execute(
            """
            SELECT route_id,service_id,incarnation,state,expires_at>clock_timestamp() AS live,
                   drain_observed_at IS NOT NULL AS observed,retired_at IS NOT NULL AS joined
              FROM metadata.app_members WHERE epoch=%s
        """,
            (change.before.epoch,),
        ).fetchall()
        return roster(config, rows, retired=retired)


def main(action, destination):
    from schemii.upgrades import Change, Upgrader

    check(
        action in {"begin", "apply"} and destination in {"single", "cluster"},
        "unknown_transition",
    )
    stage("transition-" + action + "-" + destination)
    config = fleet()
    check(config["epoch"] == 2 and "single_route" in config, "wrong_operator_manifest")
    entering = destination == "cluster"
    before = contract_for(config, 1 if entering else 2)
    marker = f"transition-{destination}.json"
    initial = action == "begin"
    receipt = {} if initial else await_record(EVIDENCE, marker, 0)
    request = uuid4() if initial else UUID(receipt["request"])
    change = Change(
        request,
        "single" if entering else "cluster",
        destination,
        before,
        replace(before, epoch=before.epoch + 1),
    )
    upgrade = Upgrader(lambda: metadata("migration"), PACKAGES)
    # The singleton must have stopped before begin to free its exclusive lock.
    # A running cluster must first observe the gate and drain each exact boot.
    proof = digest = None
    if entering or not initial:
        proof, digest = stop_record(
            config,
            destination,
            await_record(EVIDENCE, f"stopped-{destination}.json", 0),
        )
    if initial:
        check(not (EVIDENCE / marker).exists(), "duplicate_change")
        upgrade.begin(change)
        boots = inspect(config, change, retired=entering)
        save(
            EVIDENCE,
            marker,
            dict(request=str(request), source=before.epoch, boots=boots, digest=digest),
        )
    else:
        boots = inspect(config, change, retired=True)
        check(
            receipt["source"] == before.epoch
            and receipt["boots"] == boots
            and receipt["digest"] == (digest if entering else None),
            "departure_changed",
        )
        upgrade.apply(change, proof)
        with metadata("migration") as db:
            row = db.execute(
                """
               SELECT d.epoch,d.profile,d.phase,c.outcome
                 FROM metadata.deployment d JOIN metadata.deployment_changes c
                   ON c.deployment_id=d.deployment_id AND c.epoch=d.epoch-1
                WHERE c.request=%s AND c.stopped_proof=%s
            """,
                (change.request, proof),
            ).fetchone()
            check(
                row
                == dict(
                    epoch=change.after.epoch,
                    profile=destination,
                    phase="open",
                    outcome="applied",
                ),
                "publication_unconfirmed",
            )
    emit(
        sourceEpoch=before.epoch,
        destinationEpoch=change.after.epoch,
        owners=max(1, len(boots)),
    )


if __name__ == "__main__":
    run(main)
