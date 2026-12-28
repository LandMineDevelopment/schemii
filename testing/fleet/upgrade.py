"""Exact-member withdrawal checks for the private HTTPS rehearsal launcher."""

from time import monotonic, sleep
from uuid import UUID

from report import (
    EVIDENCE,
    await_record,
    check,
    emit,
    fingerprint,
    fleet,
    metadata,
    run,
    save,
    stage,
)
from schemii.common.metadata.membership import MemberRef
from schemii.upgrades import released, withdraw


def main(action, raw_index):
    stage("member-" + action)
    config = fleet()
    index = int(raw_index)
    check(0 <= index < len(config["apps"]), "unknown_member")
    check(action in {"withdraw", "drained", "retired", "replaced"}, "invalid_action")
    app = config["apps"][index]
    route = UUID(app["route_id"])
    deployment = UUID(config["deployment_id"])
    epoch = config["epoch"]
    receipt = f"withdraw-{index}.json"
    expected = (
        None if action == "withdraw" else await_record(EVIDENCE, receipt, 0)["boot"]
    )
    deadline = monotonic() + 5
    with metadata("migration") as db:
        db.execute("SET statement_timeout='1s'")
        while True:
            row = db.execute(
                """
                SELECT d.phase, m.incarnation, m.state, m.drain_observed_at IS NOT NULL AS observed,
                       m.expires_at > clock_timestamp() AS live
                FROM metadata.app_members m JOIN metadata.deployment d ON m.epoch=d.epoch
                WHERE d.deployment_id=%s AND d.epoch=%s AND d.profile='cluster' AND d.phase IN ('open','draining')
                  AND m.route_id=%s AND m.service_id=%s AND session_user='schemii_metadata_migration'
            """,
                (deployment, epoch, route, UUID(app["service_id"])),
            ).fetchone()
            check(row is not None, "unknown_incarnation")
            ref = MemberRef(deployment, epoch, route, row["incarnation"])
            boot = fingerprint(ref.incarnation.hex)
            if action == "withdraw":
                if row["phase"] == "open":
                    withdraw(db, ref)
                else:
                    check(row["state"] == "draining" and row["live"], "drain_lost")
                db.commit()
                save(EVIDENCE, receipt, {"boot": boot})
                break
            if action == "replaced":
                if (
                    row["phase"] == "open"
                    and row["state"] == "ready"
                    and row["live"]
                    and boot != expected
                    and not row["observed"]
                ):
                    break
            else:
                check(boot == expected, "wrong_incarnation")
                if action == "drained":
                    check(row["state"] == "draining" and row["live"], "drain_lost")
                    if row["observed"] and released(db, ref):
                        break
                elif (
                    row["state"] == "retired" and row["observed"] and released(db, ref)
                ):
                    break
            db.commit()
            check(monotonic() < deadline, "member_state_timeout")
            sleep(0.05)
    emit(member=index, incarnation=boot, transition=action)


if __name__ == "__main__":
    run(main)
