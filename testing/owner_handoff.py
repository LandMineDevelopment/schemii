"""Private PostgreSQL handoff checks in the upgraded, disposable recovery database."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from secrets import token_hex
from threading import Barrier
from time import CLOCK_BOOTTIME, clock_gettime_ns
from unittest import TestCase

from schemii.common.auth.service import AuthService, COOKIE
from schemii.common.auth.sessions import SessionEndedError, WriteSession
from schemii.common.auth.store import authoring_query
from schemii.common.backends import TargetOperation as Op
from schemii.common.connections.operations import (
    OperationPlacement,
    TargetBinding,
    TargetPermissions,
)
from schemii.common.connections.owner_handoff import (
    OwnerBinding,
    OwnerHandoffs,
    OwnerScope,
)
from schemii.common.metadata.config import MetadataConfig
from schemii.common.metadata.database import MetadataConnectionFactory


def fixture_id():
    # The upgrade runs in its own disposable installation. Seed 0053 before boot.
    manifest = json.loads(Path("/run/schemii/writable/manifest.json").read_bytes())
    (key,) = (d["writable_id"] for d in manifest["databases"] if d["label"] == "Notes")
    return key


def _provision(db, site, other):
    db.execute(
        """
        INSERT INTO owner_handoff.principals (login, installation, purpose) VALUES
        ('handoff_issuer', %s, 'issue'), ('handoff_executor', %s, 'redeem'),
        ('handoff_other', %s, 'redeem')
    """,
        (site, site, other),
    )
    db.execute("""
        GRANT USAGE ON SCHEMA owner_handoff TO handoff_issuer, handoff_executor, handoff_other;
        GRANT EXECUTE ON FUNCTION owner_handoff.pin_session TO handoff_issuer, handoff_executor, handoff_other;
        GRANT EXECUTE ON FUNCTION owner_handoff.issue TO handoff_issuer;
        GRANT EXECUTE ON FUNCTION owner_handoff.redeem TO handoff_executor, handoff_other;

        GRANT USAGE ON SCHEMA metadata TO handoff_issuer, handoff_executor, handoff_other;
        GRANT SELECT (user_id, disabled) ON metadata.auth_accounts TO handoff_issuer, handoff_executor;
        GRANT SELECT ON metadata.auth_user_roles, metadata.auth_roles, metadata.auth_role_connections,
            metadata.grant_versions TO handoff_issuer, handoff_executor;
        GRANT SELECT (id, owner_id, revision, backend, profile_version, writable_id)
            ON metadata.postgres_connections TO handoff_issuer, handoff_executor
    """)


def _authority(stack, env, login, purpose):
    config = MetadataConfig.from_env(env)
    role = replace(
        config,
        dsn=config.dsn.replace("user=metadata_login", "user=" + login),
        password_file="/run/" + login,
    )
    factory = stack.enter_context(closing(MetadataConnectionFactory(role)))
    with factory() as db:
        assert db.execute("SELECT current_user AS login").fetchone()["login"] == login
        functions = db.execute("""
            SELECT proname FROM pg_proc WHERE pronamespace = 'owner_handoff'::regnamespace
            AND has_function_privilege(oid, 'EXECUTE')
        """).fetchall()
        assert {row["proname"] for row in functions} == {"pin_session", purpose}
        assert db.execute("""
            SELECT NOT has_table_privilege('owner_handoff.permits','SELECT,INSERT,UPDATE,DELETE')
               AND NOT has_table_privilege('owner_handoff.principals','SELECT,INSERT,UPDATE,DELETE')
               AND NOT has_table_privilege('metadata.auth_sessions','SELECT,INSERT,UPDATE,DELETE')
               AND NOT has_column_privilege('metadata.auth_accounts','password_hash','SELECT')
               AND NOT has_table_privilege('metadata.auth_role_connections','INSERT,UPDATE,DELETE') AS limited
        """).fetchone()["limited"]
    return AuthService(factory, enabled=True, setup_token=token_hex())


def _race(operation):
    start = Barrier(2, timeout=3)

    def attempt():
        start.wait()
        try:
            return operation()
        except PermissionError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        (winner,) = [result for job in futures if (result := job.result()) is not None]
    return winner


def check_handoffs(env, factory, user, actor, profile):
    site, other, epoch, handle, physical = (token_hex(32) for _ in range(5))
    cookie = user.cookies[COOKIE]
    reference = sha256(cookie.encode()).hexdigest()
    services = user.app.state.services
    saved = services.metadata.connections.resolve_file(profile["id"]).public_profile()
    provider = services.backends.saved_registration(saved)
    with factory() as db:
        _provision(db, site, other)

    def resolve(cursor, current, session, request):
        # Live scope for one fixture-only, authorized row update. No target I/O.
        assert current == actor and request.verb == "MUTATE"
        cursor.execute(
            """
            SELECT 1 FROM metadata.postgres_connections
            WHERE id=%s AND owner_id=%s AND revision=%s AND backend='sqlite'
              AND profile_version=1 AND writable_id=%s
        """,
            (saved.id, saved.owner_id, saved.revision, saved.writable_id),
        )
        if not cursor.fetchone():
            return None
        cursor.execute(
            *authoring_query(
                actor,
                "schemii",
                connection_id=saved.id,
                required=("allow_row_updates",),
            )
        )
        grant = cursor.fetchone()
        if not grant:
            return None
        plan = OperationPlacement.describe(
            provider,
            TargetBinding(actor, "schemii", provider.identity_for(saved)),
            TargetPermissions.from_grant(saved.id, grant),
            (Op.UPDATE_ROW,),
            frozenset(),
            False,
        )
        return OwnerScope(plan, physical)

    with ExitStack() as stack:
        sender = _authority(stack, env, "handoff_issuer", "issue")
        receiver = _authority(stack, env, "handoff_executor", "redeem")
        foreign = _authority(stack, env, "handoff_other", "redeem")
        issuer = OwnerHandoffs(site, sender, resolve)
        executor = OwnerHandoffs(site, receiver, resolve)
        initiator = WriteSession(sender, cookie)
        refuses = TestCase().assertRaises
        deadline = clock_gettime_ns(CLOCK_BOOTTIME) // 1_000_000 + 30_000
        binding = OwnerBinding(
            site, epoch, 1, handle, "MUTATE", token_hex(32), deadline
        )
        permit = _race(lambda: issuer.issue(initiator, binding))
        digest = sha256(bytes.fromhex(permit)).digest()
        with factory() as db:
            record = db.execute("""
                SELECT *, expires_at <= clock_timestamp() + interval '15 seconds' AS bounded
                FROM owner_handoff.permits
            """).fetchone()
            assert record["bounded"] and record["session_ref"] == reference
            assert (
                record["token_digest"] == digest
                and record["binding"] == binding.evidence()
            )
            assert all(
                secret not in repr(record)
                for secret in (cookie, permit, handle, binding.input_digest)
            )

        for change in (
            dict(epoch=token_hex(32)),
            dict(seq=2),
            dict(handle=token_hex(32)),
            dict(verb="CALL"),
            dict(input_digest=token_hex(32)),
            dict(deadline_ms=deadline + 1),
        ):
            refuses(
                PermissionError, executor.redeem, permit, replace(binding, **change)
            )
        # Even an executor configured with the first site's ID has the wrong login.
        refuses(
            PermissionError,
            OwnerHandoffs(site, foreign, resolve).redeem,
            permit,
            binding,
        )
        refuses(PermissionError, executor.redeem, token_hex(32), binding)
        result = _race(lambda: executor.redeem(permit, binding))
        assert result.actor == actor and result.session is not initiator
        assert result.session._handoff_reference(receiver) == reference
        with factory() as db, db.cursor() as cursor:
            assert result.session.actor_on_cursor(cursor, pin=True) == actor
            assert db.execute(
                "SELECT session_ref FROM owner_handoff.permits"
            ).fetchall() == [{"session_ref": None}]
        refuses(PermissionError, executor.redeem, permit, binding)
        refuses(PermissionError, issuer.issue, initiator, binding)

        # Database expiry overrides an unexpired elapsed-realtime deadline.
        expired = replace(binding, seq=2)
        old = issuer.issue(initiator, expired)
        with factory() as db:
            db.execute(
                "UPDATE owner_handoff.permits SET expires_at=clock_timestamp() WHERE seq=2"
            )
        refuses(PermissionError, executor.redeem, old, expired)
        changed = replace(binding, seq=3)
        stale = issuer.issue(initiator, changed)
        with factory() as db:
            assert (
                db.execute("SELECT 1 FROM owner_handoff.permits WHERE seq=2").fetchone()
                is None
            )
            # Same visible grant after a revoke/regrant, different durable revision.
            db.execute(
                """
                INSERT INTO metadata.grant_versions AS v VALUES (%s, %s, 1)
                ON CONFLICT (actor_id, scope) DO UPDATE SET revision = v.revision + 1
            """,
                (actor, saved.id),
            )
        refuses(PermissionError, executor.redeem, stale, changed)
        with factory() as db:
            assert (
                db.execute(
                    "SELECT session_ref FROM owner_handoff.permits WHERE seq=3"
                ).fetchone()["session_ref"]
                is None
            )

        logged_out = replace(binding, seq=4)
        last = issuer.issue(initiator, logged_out)
        with factory() as db:
            db.execute(
                """
                INSERT INTO metadata.auth_sessions SELECT %s, user_id, expires_at
                FROM metadata.auth_sessions WHERE token_hash=%s
            """,
                (token_hex(32), reference),
            )
            assert (
                db.execute(
                    "DELETE FROM metadata.auth_sessions WHERE token_hash=%s",
                    (reference,),
                ).rowcount
                == 1
            )
        refuses(SessionEndedError, executor.redeem, last, logged_out)
        refuses(PermissionError, executor.redeem, last, logged_out)
        refuses(SessionEndedError, issuer.issue, initiator, replace(binding, seq=5))
