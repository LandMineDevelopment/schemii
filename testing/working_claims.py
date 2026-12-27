"""Durable row-edit scenarios inside the disposable adapter fixture."""

import os
import traceback
from base64 import urlsafe_b64encode
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing, contextmanager
from multiprocessing import get_context
from secrets import token_bytes, token_urlsafe
from tempfile import NamedTemporaryFile
from threading import Event
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from schemii.common.backends.files import WorkingError
from schemii.common.backends.results import RowPatch
from schemii.common.metadata.config import MetadataConfig
from schemii.common.metadata.database import MetadataConnectionFactory, MetadataMigrator, packaged_migrations


REGISTRY = "/admin/schemii-working-copies"
COPIES = "/schemii/working-copies/"
KEY = dict(storageClass="integer", value="2")


def seed_legacy(config, writable):
    """Stop at 0053, before any durable file identity was recorded."""
    from schemii import main

    history = packaged_migrations((
        main.COMMON_METADATA_MIGRATION_PACKAGE, main.SCHEMII_METADATA_MIGRATION_PACKAGE,
        main.SCHEMOO_METADATA_MIGRATION_PACKAGE, main.SCHEMER_METADATA_MIGRATION_PACKAGE,
    ))
    profile = "work_" + uuid4().hex
    operations = {uuid4(), uuid4()}
    with closing(MetadataConnectionFactory(config)) as factory:
        assert MetadataMigrator(factory, history[:53]).migrate() == 53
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
            yield admin, user, admin.app.state.services.metadata.connection_factory


def grant(profiles):
    connections = [dict(owner_id=p["ownerId"], connection_id=p["id"],
                        allow_authoring=True, allow_row_updates=True) for p in profiles]
    return dict(direct_access=dict(capabilities=["schemii:access"], connections=connections))


def register(api, admin, writable):
    return api(admin, "POST", REGISTRY, dict(writableId=writable), 201)


def setup(api, admin, user, writable, root, author):
    body = dict(**root, display_name="Admin", setup_token=os.environ["SCHEMII_SETUP_TOKEN"])
    assert api(admin, "POST", "/auth/setup", body)["is_admin"]
    if writable is None:
        copies = api(admin, "GET", REGISTRY + "/available")["workingCopies"]
        writable, = (item["writableId"] for item in copies if item["label"] == "Notes")
    profile = register(api, admin, writable)
    account = dict(**author, display_name="Editor", **grant([profile]))
    actor = api(admin, "POST", "/admin/accounts", account, 201)["id"]
    api(user, "POST", "/auth/login", author)
    return actor, profile


class Editor:
    def __init__(self, api, user, actor, profile):
        self.api = api
        self.user = user
        self.path = COPIES + profile["id"]
        self.binding = dict(actorId=actor, revision=profile["revision"])

    def read(self, title):
        body = dict(**self.binding, table="notes", key=KEY)
        result = self.api(self.user, "POST", self.path + "/row", body)
        assert result["columns"] == ["id", "title"]
        assert result["row"] == [KEY, dict(storageClass="text", value=title)]
        return result

    def change(self, row, title):
        change = dict(column="title", value=dict(storageClass="text", value=title))
        return dict(**self.binding, table="notes", key=KEY, operationId=str(uuid4()), changes=[change],
                    rowDigest=row["rowDigest"], schemaFingerprint=row["schemaFingerprint"])

    def save(self, body, outcome):
        result = self.api(self.user, "POST", self.path + "/save", body)
        assert result == dict(operationId=body["operationId"], outcome=outcome)

    def replay(self, body, outcome):
        query = dict(**self.binding, operationId=body["operationId"])
        status = self.api(self.user, "POST", self.path + "/status", query)
        assert status == dict(operationId=body["operationId"], outcome=outcome)
        self.save(body, outcome)

    def blocked(self, *, legacy=False):
        current = self.read("pending")
        request = self.change(current, "blocked")
        if legacy:
            error = self.api(self.user, "POST", self.path + "/save", request, 503)["error"]
            assert error["code"] == "working_uncertain"
        else:
            self.save(request, "busy")
        assert self.read("pending") == current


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
def lose_publication(factory):
    # Fail only the final publication. A sequence proves the trigger ran even on rollback.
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
        cursor.execute("""
            CREATE TRIGGER lose_publication BEFORE UPDATE OF outcome ON schemii.working_outcomes
            FOR EACH ROW WHEN (NEW.outcome = 'committed') EXECUTE FUNCTION schemii.fail_publication()
        """)
    try:
        yield
    finally:
        with factory() as connection, connection.cursor() as cursor:
            cursor.execute("DROP TRIGGER lose_publication ON schemii.working_outcomes")
            cursor.execute("SELECT is_called, last_value FROM schemii.lost_publication")
            assert cursor.fetchone() == {"is_called": True, "last_value": 1}
            cursor.execute("DROP FUNCTION schemii.fail_publication()")
            cursor.execute("DROP SEQUENCE schemii.lost_publication")


def check_upgrade(api, origin, writable, key, root, author):
    env = settings("legacy", key)
    deleted, operations = seed_legacy(MetadataConfig.from_env(env), writable)
    # Normal startup upgrades the same metadata store, with no surviving profile to match.
    with application(origin, env) as (admin, user, factory):
        actor, profile = setup(api, admin, user, writable, root, author)
        assert profile["id"] != deleted
        Editor(api, user, actor, profile).blocked(legacy=True)
        with factory() as connection, connection.cursor() as cursor:
            cursor.execute("""
                SELECT operation_id FROM schemii.working_outcomes
                WHERE profile_id = %s AND outcome = 'uncertain' AND nonce IS NULL
                    AND claimed_at IS NULL AND writable_id IS NULL AND store_id IS NULL AND inode IS NULL
            """, (deleted,))
            assert {row["operation_id"] for row in cursor.fetchall()} == operations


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


def overlapping_save(editor, before, saved):
    from schemii.schemii.working_claims import WorkingClaim

    admitted, release = Event(), Event()
    reserve = WorkingClaim.reserve

    def pause(*args):
        nonce = reserve(*args)  # The real transaction committed and returned its connection.
        admitted.set()
        assert release.wait(5)
        return nonce

    other = editor.change(before, "competing")
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with patch.object(WorkingClaim, "reserve", pause):
                writer = pool.submit(editor.save, saved, "committed")
                assert admitted.wait(5)
            editor.save(saved, "uncertain")
            editor.save(other, "busy")
            assert not writer.done()
        finally:
            release.set()
        writer.result()
    editor.replay(other, "busy")
    changed = dict(saved, operationId=other["operationId"])
    error = editor.api(editor.user, "POST", editor.path + "/save", changed, 409)["error"]
    assert error["code"] == "working_stale"


def commit_row(editor, factory, writable, *, overlap=False):
    before = editor.read("Café")
    saved = editor.change(before, "new")
    if overlap:
        overlapping_save(editor, before, saved)
    else:
        editor.save(saved, "committed")
    current = editor.read("new")
    original = evidence(factory, saved, "committed", writable, current)
    return before, saved, current, original


def check_edit(api, origin, writable):
    with claim_settings() as (env, root, author), application(origin, env) as (admin, user, factory):
        actor, first = setup(api, admin, user, writable, root, author)
        editor = Editor(api, user, actor, first)
        before, saved, current, _ = commit_row(editor, factory, writable)
        editor.replay(saved, "committed")
        editor.save(editor.change(before, "stale"), "stale")
        assert editor.read("new") == current


class RestartFailure(Exception):
    """Carry only safe diagnostics across the process boundary."""


def failure(error, *files):
    if isinstance(error, RestartFailure):
        return dict(stage="restart", **error.args[0])
    frames = traceback.extract_tb(error.__traceback__)
    lines = [f.lineno for f in frames if f.filename == __file__ or f.filename in files]
    return dict(error=type(error).__name__, lines=lines)


def restart_worker(api, *args):
    try:
        check_restart(api, *args)
    except Exception as error:
        raise RestartFailure(failure(error, api.__code__.co_filename)) from None


@contextmanager
def stage(timings, name):
    start = monotonic()
    try:
        yield
    finally:
        timings[name] = round((monotonic() - start) * 1000, 3)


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

        # The new interpreter shares only durable storage and the fixture inputs.
        with stage(timings, "restart"), ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as process:
            process.submit(restart_worker, api, origin, env, root, author, actor, first,
                           (saved, current, original), (pending, latest, claim)).result()
        with stage(timings, "upgrade"):
            check_upgrade(api, origin, writable, env["SCHEMII_METADATA_ENCRYPTION_KEY_FILE"], root, author)


def check_restart(api, origin, env, root, author, actor, first, committed, uncertain):
    saved, current, original = committed
    pending, latest, claim = uncertain
    writable = first["writableId"]
    with application(origin, env) as (admin, user, factory):
        api(admin, "POST", "/auth/login", root)
        alias = register(api, admin, writable)
        assert alias["id"] != first["id"]
        api(admin, "PATCH", "/admin/accounts/" + actor, grant([first, alias]))
        api(user, "POST", "/auth/login", author)
        editor = Editor(api, user, actor, first)
        editor.replay(saved, "committed")
        editor.replay(pending, "uncertain")
        other = Editor(api, user, actor, alias)
        error = api(user, "POST", other.path + "/save", dict(saved, **other.binding), 409)["error"]
        assert error["code"] == "working_stale"
        other.blocked()
        assert evidence(factory, pending, "uncertain", writable, latest) == claim
        assert evidence(factory, saved, "committed", writable, current) == original
