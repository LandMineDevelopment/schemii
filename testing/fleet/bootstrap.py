"""One-shot, empty-database rehearsal bootstrap on the isolated database network."""

from contextlib import nullcontext

from report import (
    ADMIN,
    PACKAGES,
    SECRETS,
    check,
    contract_for,
    emit,
    fleet,
    metadata,
    run,
    stage,
)


def seed_analytics():
    import psycopg

    with psycopg.connect(
        host="demo-postgres",
        port=5432,
        dbname="analytics",
        user="analyst",
        password=(SECRETS / "analyst").read_text().strip(),
        sslmode="disable",
        connect_timeout=3,
    ) as db:
        db.execute(
            "CREATE TABLE public.transfers (id integer PRIMARY KEY, title text NOT NULL)"
        )
        # Stream enough pages for an observed Stop. No deliberate sleeps in the application.
        count = db.execute("""INSERT INTO public.transfers
            SELECT i, repeat(md5(i::text),8) FROM generate_series(1,65536) i""").rowcount
        check(count == 65536, "transfer_seed")
        db.execute("ANALYZE public.transfers")
    emit(rows=count)


def install_privileges(db, single):
    # The sole migration login creates and owns these schemas. No running app
    # sees its credential. The compatibility records are not application data.
    from psycopg import sql

    runtime = sql.SQL(
        "schemii_metadata_ordinary,schemii_metadata_control,schemii_metadata_recovery"
    )
    if single:
        runtime += sql.SQL(",schemii_metadata_single")
    domains = sql.SQL("metadata,schemii,schemoo,schemer")
    for statement in (
        "GRANT USAGE ON SCHEMA {0} TO {1}",
        "GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA {0} TO {1}",
        "GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA {0} TO {1}",
        "REVOKE INSERT,UPDATE,DELETE ON metadata.schema_migrations,metadata.deployment,metadata.deployment_changes,metadata.unconfirmed_members FROM {1}",
        # Membership must be able to pin the singleton with SELECT FOR SHARE.
        "GRANT UPDATE(singleton) ON metadata.deployment TO {1}",
        "REVOKE INSERT,UPDATE,DELETE ON metadata.permit_policy FROM {1}",
        "GRANT UPDATE(lane) ON metadata.permit_policy TO {1}",
    ):
        db.execute(sql.SQL(statement).format(domains, runtime))
    db.execute("GRANT USAGE ON SCHEMA metadata TO schemii_metadata_readiness")
    db.execute(
        "GRANT SELECT ON metadata.deployment,metadata.app_members TO schemii_metadata_readiness"
    )


def main(profile="cluster"):
    stage("bootstrap-gate")
    from schemii.common.auth.routes import Setup
    from schemii.common.auth.service import AuthService
    from schemii.common.metadata.capacity import MetadataBudget
    from schemii.common.metadata.database import MetadataMigrator, packaged_migrations
    from schemii.common.metadata.membership import SERVING_LOCK

    config = fleet()
    single = "single_route" in config
    check(profile == ("single" if single else "cluster"), "wrong_bootstrap_profile")
    contract = contract_for(config, 1)
    with metadata("migration") as db:
        row = db.execute(
            """SELECT current_user AS login,current_database() AS db,
            pg_try_advisory_lock(%s) AS exclusive,
            to_regnamespace('metadata') IS NULL AS fresh""",
            (SERVING_LOCK,),
        ).fetchone()
        check(
            row
            == dict(
                login="schemii_metadata_migration",
                db="schemii",
                exclusive=True,
                fresh=True,
            ),
            "requires_fresh_exclusive_database",
        )
        expected = MetadataBudget().roles
        if single:
            expected["schemii_metadata_single"] = 16
        roles = db.execute(
            """SELECT rolname,rolconnlimit FROM pg_roles
            WHERE rolname=ANY(%s) AND rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole
                OR rolreplication OR rolbypassrls OR rolinherit)""",
            (list(expected),),
        ).fetchall()
        check(
            {r["rolname"]: r["rolconnlimit"] for r in roles} == expected,
            "metadata_role_limits",
        )
        stage("bootstrap-migrate")
        count = MetadataMigrator(packaged_migrations(PACKAGES)).migrate(db)
        check(
            db.execute(
                """UPDATE metadata.deployment SET phase='upgrading',deployment_id=%s
                     WHERE epoch=1 AND phase='open' AND profile='single'""",
                (contract.deployment_id,),
            ).rowcount
            == 1,
            "unexpected_initial_gate",
        )
        db.commit()
        emit(migrations=count, roles=len(roles))
        stage("bootstrap-target")
        seed_analytics()
        stage("bootstrap-identity")
        token = (SECRETS / "account_setup_token").read_text().strip()
        account = Setup(
            username=ADMIN,
            display_name="Fleet administrator",
            setup_token=token,
            password=(SECRETS / "admin_password").read_text().strip(),
        )
        # Reuse the exclusive session, including its single reserved login slot.
        auth = AuthService(lambda: nullcontext(db), enabled=True, setup_token=token)
        auth.create_user(account, setup_token=token)
        stage("bootstrap-capacity")
        install_privileges(db, single)
        for lane, actor, resource in (
            ("target", None, 8),
            ("monitor", None, 2),
            ("retained", 6, None),
            ("report", None, 4),
            ("report-export", None, 2),
            ("ai-turn", 1, 4),
        ):
            db.execute(
                "INSERT INTO metadata.permit_policy(lane,revision,actor,resource) VALUES (%s,1,%s,%s)",
                (lane, actor, resource),
            )
        check(
            db.execute(
                "SELECT actor FROM metadata.permit_policy WHERE lane='bulk'"
            ).fetchone()
            == {"actor": 1},
            "bulk_policy",
        )
        check(
            db.execute(
                """UPDATE metadata.deployment SET profile=%s,phase='open',
            protocol=%s,schema_digest=%s,policy_version=%s,key_version=%s
            WHERE deployment_id=%s AND epoch=%s AND phase='upgrading' AND profile='single'""",
                (
                    profile,
                    contract.protocol,
                    contract.schema_digest,
                    contract.policy_version,
                    contract.key_version,
                    contract.deployment_id,
                    contract.epoch,
                ),
            ).rowcount
            == 1,
            "bootstrap_fence",
        )
        db.commit()
        emit(profile=profile, epoch=contract.epoch, protocol=contract.protocol)


if __name__ == "__main__":
    run(main)
