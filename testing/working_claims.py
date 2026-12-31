"""Durable edits, reviewed changes and recovery inside the disposable adapter fixture."""

import os
import traceback
from base64 import urlsafe_b64encode
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, contextmanager
from multiprocessing import get_context
from secrets import token_bytes, token_urlsafe
from tempfile import NamedTemporaryFile
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from schemii.common.backends.files import WorkingError
from schemii.common.backends.results import RowPatch
from schemii.common.metadata.config import MetadataConfig
from schemii.common.metadata.database import MetadataConnectionFactory, MetadataMigrator, packaged_migrations

import adapter_fixtures
import model_relationships
import working_reviews
from working_reviews import COPIES, DIAGRAMS, REVIEWS, Reviews, batch, checkpoint, grant, register, resources, stage


def migration_history():
    from schemii import main

    return packaged_migrations((
        main.COMMON_METADATA_MIGRATION_PACKAGE, main.SCHEMII_METADATA_MIGRATION_PACKAGE,
        main.SCHEMOO_METADATA_MIGRATION_PACKAGE, main.SCHEMER_METADATA_MIGRATION_PACKAGE,
    ))


def seed_legacy(config, writable):
    """Seed unknown file identities at 0053 and pre-activation grants at 0061."""
    history = migration_history()
    profile = "work_" + uuid4().hex
    operations = {uuid4(), uuid4()}
    with closing(MetadataConnectionFactory(config)) as factory:
        with factory() as db:
            assert MetadataMigrator(history[:53]).migrate(db) == 53
        with factory() as connection, connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO metadata.postgres_connections
                    (id, owner_id, name, ownership, backend, writable_id)
                VALUES (%s, 'user_schemii_connection_pool', 'Retired', 'schemii', 'sqlite', %s)
            """, (profile, writable))
            for operation in operations:
                cursor.execute("""
                    INSERT INTO schemii.working_outcomes
                        (operation_id, actor_id, profile_id, revision, request_fingerprint)
                    VALUES (%s, 'retired', %s, 1, %s)
                """, (operation, profile, token_bytes(32)))
            cursor.execute("DELETE FROM metadata.postgres_connections WHERE id = %s", (profile,))
            assert cursor.rowcount == 1
        # The previous UI offered review only. Preserve that access, but do not
        # activate dormant import grants or grant approval during upgrade.
        with factory() as db:
            assert MetadataMigrator(history[:61]).migrate(db) == 61
        with factory() as connection, connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO metadata.postgres_connections (id, owner_id, name, ownership, backend, writable_id)
                VALUES (%s, 'user_schemii_connection_pool', 'Legacy', 'schemii', 'sqlite', %s)
            """, ("work_" + uuid4().hex, writable))
            cursor.execute("""INSERT INTO metadata.auth_roles VALUES ('prior', 'Prior', '["schemii:access"]')""")
            cursor.execute("""
                INSERT INTO metadata.auth_role_connections
                    (role_id, connection_id, owner_id, allow_authoring, allow_schema_changes, allow_import, allow_ai)
                SELECT 'prior', id, owner_id, true, true, true, true FROM metadata.postgres_connections
                WHERE writable_id = %s
            """, (writable,))
            assert cursor.rowcount == 1
            working_reviews.legacy_receipt(cursor)
    return profile, operations


def settings(database, key):
    return dict(
        SCHEMII_STORAGE_MODE="postgresql",
        SCHEMII_METADATA_DSN=f"host=127.0.0.1 port=55432 dbname={database} user=metadata_login sslmode=disable",
        SCHEMII_METADATA_PASSWORD_FILE="/run/metadata",
        SCHEMII_METADATA_ENCRYPTION_KEY_FILE=key,
    )


@contextmanager
def application(origin, env):
    from schemii.main import create_app

    options = dict(base_url=origin, headers={"Origin": origin}, follow_redirects=False)
    with patch.dict(os.environ, env):
        with TestClient(create_app(), **options) as admin, closing(TestClient(admin.app, **options)) as user:
            # Keep separate cookie jars on the one event loop that owns the application.
            user.portal = admin.portal
            yield admin, user, admin.app.state.services.metadata.connection_factory


def setup(api, admin, user, writable, root, author):
    adapter_fixtures.setup_admin(api, admin, root)
    profile = register(api, admin, writable or resources(api, admin)["Notes"])
    account = dict(**author, display_name="Editor", **grant([profile]))
    actor = api(admin, "POST", "/admin/accounts", account, 201)["id"]
    api(user, "POST", "/auth/login", author)
    return actor, profile


class Editor:
    def __init__(self, api, user, actor, profile, table="notes", key="2"):
        self.api = api
        self.user = user
        self.path = COPIES + profile["id"]
        self.table, self.key = table, dict(storageClass="integer", value=key)
        self.binding = dict(actorId=actor, revision=profile["revision"])

    def read(self, title):
        body = dict(**self.binding, table=self.table, key=self.key)
        result = self.api(self.user, "POST", self.path + "/row", body)
        assert result["columns"] == ["id", "title"]
        assert result["row"] == [self.key, dict(storageClass="text", value=title)]
        return result

    def change(self, row, title):
        change = dict(column="title", value=dict(storageClass="text", value=title))
        return dict(**self.binding, table=self.table, key=self.key, operationId=str(uuid4()), changes=[change],
                    rowDigest=row["rowDigest"], schemaFingerprint=row["schemaFingerprint"])

    def save(self, body, outcome):
        result = self.api(self.user, "POST", self.path + "/save", body)
        assert result == dict(operationId=body["operationId"], outcome=outcome)

    def replay(self, body, outcome):
        query = dict(**self.binding, operationId=body["operationId"])
        status = self.api(self.user, "POST", self.path + "/status", query)
        assert status == dict(operationId=body["operationId"], outcome=outcome)
        self.save(body, outcome)

    def blocked(self, title="pending", *, legacy=False):
        current = self.read(title)
        request = self.change(current, "blocked")
        if legacy:
            error = self.api(self.user, "POST", self.path + "/save", request, 503)["error"]
            assert error["code"] == "working_uncertain"
        else:
            self.save(request, "busy")
            self.replay(request, "busy")
        assert self.read(title) == current


def evidence(factory, request, outcome, writable, row):
    with factory() as connection, connection.cursor() as cursor:
        cursor.execute("""
            SELECT outcome, nonce, claimed_at, store_id, writable_id, device, inode, birth,
                   started_digest, intended_digest
            FROM schemii.working_outcomes WHERE operation_id = %s
        """, (request["operationId"],))
        receipt, = cursor.fetchall()
    assert receipt["outcome"] == outcome and receipt["nonce"] and receipt["claimed_at"]
    assert receipt["writable_id"] == writable and len(receipt["store_id"]) == 64
    assert receipt["started_digest"] == request["rowDigest"]
    assert receipt["intended_digest"] == row["rowDigest"] != request["rowDigest"]
    assert receipt["device"] > 0 and receipt["inode"] > 0 and receipt["birth"]
    return receipt


@contextmanager
def lose_publication(factory, *, approval=False):
    # Fail the last approval before SQLite commit or publication afterwards.
    # A nontransactional sequence proves the trigger fired exactly once.
    table = "working_approvals" if approval else "working_outcomes"
    event = "INSERT" if approval else "UPDATE OF outcome"
    condition = "" if approval else "WHEN (NEW.outcome = 'committed')"
    with factory() as connection, connection.cursor() as cursor:
        cursor.execute("CREATE SEQUENCE schemii.lost_publication")
        cursor.execute("""
            CREATE FUNCTION schemii.fail_publication() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM nextval('schemii.lost_publication');
                RAISE EXCEPTION 'fixture publication failed';
            END;
            $$
        """)
        cursor.execute(f"""
            CREATE TRIGGER lose_publication BEFORE {event} ON schemii.{table}
            FOR EACH ROW {condition} EXECUTE FUNCTION schemii.fail_publication()
        """)
    try:
        yield
    finally:
        with factory() as connection, connection.cursor() as cursor:
            cursor.execute(f"DROP TRIGGER lose_publication ON schemii.{table}")
            cursor.execute("SELECT is_called, last_value FROM schemii.lost_publication")
            assert cursor.fetchone() == {"is_called": True, "last_value": 1}
            cursor.execute("DROP FUNCTION schemii.fail_publication()")
            cursor.execute("DROP SEQUENCE schemii.lost_publication")


def check_upgrade(api, origin, timings):
    from owner_handoff import check_handoffs, fixture_id
    with claim_settings() as (env, root, author), stage(timings, "upgrade"):
        writable, key = fixture_id(), env["SCHEMII_METADATA_ENCRYPTION_KEY_FILE"]
        env = settings("legacy", key)
        deleted, operations = seed_legacy(MetadataConfig.from_env(env), writable)
        with application(origin, env) as (admin, user, factory):
            actor, profile = setup(api, admin, user, writable, root, author)
            adapter_fixtures.check_store_contention(origin, key)
            assert profile["id"] != deleted
            Editor(api, user, actor, profile).blocked("Café", legacy=True)
            with factory() as connection, connection.cursor() as cursor:
                cursor.execute("""
                    SELECT operation_id FROM schemii.working_outcomes
                    WHERE profile_id = %s AND outcome = 'uncertain' AND nonce IS NULL
                        AND claimed_at IS NULL AND writable_id IS NULL AND store_id IS NULL AND inode IS NULL
                """, (deleted,))
                assert {row["operation_id"] for row in cursor.fetchall()} == operations
                working_reviews.upgraded_receipt(cursor)
                cursor.execute("""
                    SELECT allow_schema_changes, allow_schema_apply, allow_import, allow_ai, allow_ai_write
                    FROM metadata.auth_role_connections WHERE role_id = 'prior'
                """)
                assert cursor.fetchall() == [dict(allow_schema_changes=True, allow_schema_apply=False, allow_import=False,
                                                  allow_ai=True, allow_ai_write=False)]
            with stage(timings, "handoff"):
                check_handoffs(env, factory, user, actor, profile)


def check_memory(choice):
    writes = {"update_row", "migration_review", "migration_apply", "bulk_import"}
    assert choice["available"] and choice["canReview"]
    assert not choice["canCheckOutcome"] and writes.isdisjoint(choice["actions"])


def check_unclaimed(db, refusal):
    before = db.row("notes", "2")
    change = RowPatch("notes", "2", before.schema_fingerprint, before.row_digest, {"title": ("text", "new")})
    with refusal(WorkingError, "working_denied"):
        db.update_row(change)


@contextmanager
def claim_settings():
    root = dict(username="admin", password=token_urlsafe())
    author = dict(username="editor", password=token_urlsafe())
    with NamedTemporaryFile() as key:
        key.write(urlsafe_b64encode(token_bytes(32)))
        key.flush()
        yield settings("claims", key.name), root, author


def commit_row(editor, factory, writable, *, overlap=False):
    before = editor.read("Café")
    saved = editor.change(before, "new")
    if overlap:
        working_reviews.overlapping_save(editor, before, saved)
    else:
        editor.save(saved, "committed")
    current = editor.read("new")
    original = evidence(factory, saved, "committed", writable, current)
    return before, saved, current, original


def check_exclusion(config, refusal):
    from schemii.common.backends.registry import BackendRegistry
    # Metadata-only helpers can coexist. Another serving runtime cannot.
    with closing(BackendRegistry.from_config(config)), refusal(WorkingError, "working_busy"):
        BackendRegistry.from_config(config, serving=True).close()


def check_edit(api, origin, writable, case):
    with claim_settings() as (env, root, author), application(origin, env) as (admin, user, factory):
        with case("edit"):
            actor, first = setup(api, admin, user, writable, root, author)
            editor = Editor(api, user, actor, first)
            before, saved, current, _ = commit_row(editor, factory, writable)
            editor.replay(saved, "committed")
            editor.save(editor.change(before, "stale"), "stale")
            assert editor.read("new") == current
        approved_changes(api, admin, user, actor, case, factory)


class RestartFailure(Exception):
    """Carry only safe diagnostics across the process boundary."""


def failure(error, *files):
    if isinstance(error, RestartFailure):
        return dict(stage="restart", **error.args[0])
    files = (*files, working_reviews.__file__, adapter_fixtures.__file__, model_relationships.__file__)
    frames = traceback.extract_tb(error.__traceback__)
    lines = [f.lineno for f in frames if f.filename == __file__ or f.filename in files
             or f.filename.endswith("/owner_handoff.py")]
    return dict(error=type(error).__name__, lines=lines)


def restart_worker(check, api, *args):
    try:
        check(api, *args)
    except Exception as error:
        raise RestartFailure(failure(error, api.__code__.co_filename)) from None


def restart(timings, check, api, *args):
    with stage(timings, "restart"), ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as process:
        process.submit(restart_worker, check, api, *args).result()


def check_assistant(api, origin, timings):
    with claim_settings() as (env, root, author), application(origin, env) as (admin, user, factory):
        with stage(timings, "review"):
            actor, _ = setup(api, admin, user, None, root, author)
            work = Reviews(api, user, actor)
            target = register(api, admin, resources(api, admin)["Actions"])
            api(admin, "PATCH", "/admin/accounts/" + actor, grant([target], updates=False, changes=True))
            role = work.apply_role(admin, target, assistant=True)
            work.permissions(target, {"migration_review", "migration_apply"})
            saved = work.design(target)
            plan = work.review(saved)
        with stage(timings, "approval"):
            chat = work.assistant(target, plan)
            work.verify_rebuild(factory, target, saved, plan)
            work.apply(plan, "committed")  # A direct replay sees the assistant receipt.
        with stage(timings, "revocation"):
            work.revoke_role(admin, role, target)
            work.revoked_attachment(chat, plan)
            work.permissions(target, {"bulk_import"})


def check_recovery(api, origin, timings):
    with claim_settings() as (env, root, author):
        with stage(timings, "interruption"), application(origin, env) as (admin, user, factory):
            actor, first = setup(api, admin, user, None, root, author)
            writable = first["writableId"]
            editor = Editor(api, user, actor, first)
            # Preserve a known prior commit alongside the unresolved receipt.
            _, saved, current, original = commit_row(editor, factory, writable, overlap=True)
            pending = editor.change(current, "pending")
            with lose_publication(factory):
                editor.save(pending, "uncertain")
            latest = editor.read("pending")
            claim = evidence(factory, pending, "uncertain", writable, latest)
            assert claim["nonce"] != original["nonce"]
            assert all(claim[k] == original[k] for k in ("store_id", "device", "inode", "birth"))
            editor.blocked()
            interrupted = interrupt(api, admin, user, actor, first, factory)

        restart(timings, check_restart, api, origin, env, root, author, actor, first,
                (saved, current, original), (pending, latest, claim), interrupted)


def check_restart(api, origin, env, root, author, actor, first, committed, uncertain, interrupted):
    saved, current, original = committed
    pending, latest, claim = uncertain
    writable = first["writableId"]
    with application(origin, env) as (admin, user, factory):
        owner = api(admin, "POST", "/auth/login", root)["user"]["id"]
        api(user, "POST", "/auth/login", author)
        recover(api, factory, Reviews(api, user, actor), Reviews(api, admin, owner), *interrupted)
        alias = register(api, admin, writable)
        assert alias["id"] != first["id"]
        api(admin, "PATCH", "/admin/accounts/" + actor, grant([first, alias]))
        editor = Editor(api, user, actor, first)
        editor.replay(saved, "committed")
        editor.replay(pending, "uncertain")
        other = Editor(api, user, actor, alias)
        error = api(user, "POST", other.path + "/save", dict(saved, **other.binding), 409)["error"]
        assert error["code"] == "working_stale"
        other.blocked()
        assert evidence(factory, pending, "uncertain", writable, latest) == claim
        assert evidence(factory, saved, "committed", writable, current) == original
        admin.app.state.services.backends.close()
        editor.replay(saved, "committed")
        working_reviews.file_identities(factory, actor)


def approved_changes(api, admin, user, actor, case, factory):
    work = Reviews(api, user, actor)
    resource = resources(api, admin)["Actions"]
    target, cascade = (register(api, admin, resource) for _ in range(2))
    assert target["id"] != cascade["id"]
    accounts = "/admin/accounts/" + actor
    denied = (404, "workspace_not_found")
    initial = batch((2, "kept"))
    child = ["id", "parent_id", "order_id"]

    with case("review"):
        api(admin, "PATCH", accounts, grant([target], apply=True), 422)
        api(admin, "PATCH", accounts, grant([target, cascade], updates=False, changes=True))
        work.permissions(target, {"migration_review"})
        work.review(work.opened(target), initial, denied)
        unsafe = work.design(cascade, "parents", "label TEXT, memo TEXT")
        work.review(unsafe, error=(403, "working_denied"))
        work.rows(target, "parents", ["id", "label"], [["1", "parent"]])
        work.rows(target, "children", child, [["7", "1", "1"]])
        safe = work.design(target)
        plan = work.review(safe)
        assert plan["table"] == "parts" and plan["rows"] == 2
        assert plan["additions"] == ["memo"] and plan["requiredBytes"] > 0
        work.apply(plan, error=denied)

    with case("reviewed-apply"):
        # A second role cannot approve the original role's review.
        role = work.apply_role(admin, target)
        work.permissions(target, {"migration_review", "migration_apply"})
        work.apply(plan, error=denied)
        plan = work.review(safe)
        work.apply(plan, confirmed=False, error=(403, "working_denied"))
        work.apply(plan, "committed", replay=True)
        fresh = work.verify_rebuild(factory, target, safe, plan)
        work.revoke_role(admin, role, target)
        work.permissions(target, {"bulk_import"})
        insert = work.review(fresh, initial)
        changed = batch((88, "different"))
        work.apply(insert, data=changed, error=(409, "working_stale"))
        work.apply(insert, "committed", initial, replay=True)
        work.apply(insert, data=changed, error=(409, "working_stale"))
        checkpoint(factory, insert, "committed", False)
        # The second insert must abort both rows despite REPLACE and a cascading child.
        conflict = batch((3, "uncommitted"), (4, "original"))
        work.apply(work.review(fresh, conflict), "validation", conflict)
        work.rows(target, "orders", initial["columns"], [["1", "original"], ["2", "kept"]])
        work.rows(target, "children", child, [["7", "1", "1"]])


def interrupt(api, admin, user, actor, first, factory):
    work = Reviews(api, user, actor)
    files = resources(api, admin)
    target = register(api, admin, files["Actions"])
    old, alias = (register(api, admin, files["Interrupted"]) for _ in range(2))
    assert old["id"] != alias["id"]
    rights = grant([first, target, old, alias], changes=True, apply=True, imports=True)
    api(admin, "PATCH", "/admin/accounts/" + actor, rights)
    initial, later = batch((2, "kept")), batch((3, "later"))
    saved = work.design(target)
    stale = work.review(saved, later)
    work.apply(work.review(saved, initial), "committed", initial)
    work.apply(stale, data=later, error=(409, "working_stale"))
    work.review(saved, error=(409, "working_backup_required"))
    pending = work.review(saved, later)
    with lose_publication(factory):
        work.apply(pending, "uncertain", later, replay=True)
    checkpoint(factory, pending, "uncertain", False)
    work.rows(target, "orders", initial["columns"], [["1", "original"], ["2", "kept"], ["3", "later"]])

    # Interrupt approval after both checkpoints. The native rollback keeps the
    # exact backup valid, so the alias can reach the real DDL reservation.
    change = work.review(work.design(old))
    other = work.design(alias)
    assert other["id"] != change["workspaceId"]
    retry, upload = work.review(other), work.review(other, initial)
    with lose_publication(factory, approval=True):
        work.apply(change, "uncertain")
    proof = checkpoint(factory, change, "uncertain", None)
    assert proof["profile_id"] == old["id"] and proof["fingerprint"] == other["fingerprint"]
    return files["Recovery"], alias, other, change, proof, retry, upload, initial


def recover(api, factory, work, admin, resource, alias, other, change, proof, retry, upload, data):
    work.apply(change, "uncertain", replay=True)
    work.apply(retry, "busy", replay=True)
    work.apply(upload, "busy", data, replay=True)
    Editor(api, work.user, work.actor, alias, "parts", "3").blocked("élan")

    replacement = register(api, admin.user, resource)
    rights = grant([replacement, alias], updates=False, imports=True)
    api(admin.user, "PATCH", "/admin/accounts/" + admin.actor, rights)
    fresh = admin.opened(replacement)
    assert fresh["id"] != proof["workspace_id"] and fresh["fingerprint"] == proof["fingerprint"]
    plan = admin.review(fresh, data)
    operation = change["reviewId"]
    path = REVIEWS + operation + "/disposition"
    decision = dict(**admin.who, replacementReviewId=plan["reviewId"], evidenceDigest=proof["started_digest"], batch=data)
    denied = api(work.user, "POST", path, dict(decision, **work.who), 403)
    assert denied["error"]["code"] == "working_denied"
    same_file = admin.review(admin.opened(alias), data)
    claim = dict(decision, replacementReviewId=same_file["reviewId"])
    assert api(admin.user, "POST", path, claim, 409)["error"]["code"] == "working_stale"
    assert api(admin.user, "POST", path, decision) == dict(operationId=operation, recorded=True)
    admin.apply(plan, "committed", data)
    new = checkpoint(factory, plan, "committed", False)
    assert new["writable_id"] == resource != proof["writable_id"]
    assert any(new[k] != proof[k] for k in ("device", "inode", "birth"))
    admin.rows(replacement, "orders", data["columns"], [["1", "original"], ["2", "kept"]])
    # A replay alone would return the old busy receipt without testing the fence.
    another = work.review(other, data)
    assert another["reviewId"] != upload["reviewId"]
    work.apply(another, "busy", data, replay=True)
    work.rows(alias, "orders", data["columns"], [["1", "original"]])
    denied = api(work.user, "DELETE", DIAGRAMS + "/" + proof["workspace_id"],
                 params=dict(expectedRevision=proof["saved_revision"]), status=409)
    assert denied["error"]["code"] == "working_quarantined"
    assert denied["error"]["retryable"] is False
    assert checkpoint(factory, change, "uncertain", None) == proof
    with factory() as connection, connection.cursor() as cursor:
        cursor.execute("""
            SELECT d.actor_id, d.evidence_digest FROM schemii.working_dispositions d
            JOIN metadata.auth_audit a ON a.actor_id = d.actor_id AND a.target_id = d.operation_id::text
            WHERE d.operation_id = %s AND d.replacement_review_id = %s AND a.action = 'working_isolated_recovery'
        """, (operation, plan["reviewId"]))
        assert cursor.fetchall() == [dict(actor_id=admin.actor, evidence_digest=decision["evidenceDigest"])]
