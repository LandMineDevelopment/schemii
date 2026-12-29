"""Durable handoff checks on the DDL lane's authenticated, disposable store."""

from contextlib import closing, contextmanager
from uuid import uuid4

from schemii.common.metadata.config import MetadataConfig
from schemii.common.metadata.database import MetadataConnectionFactory, MetadataMigrator

from working_claims import application, claim_settings, migration_history

WORKSPACES = "/schemii/workspaces"


@contextmanager
def upgraded_store(origin):
    """Make the real DDL workflow start from a populated pre-portable database."""
    with claim_settings() as (env, root, login):
        existing = "ws_" + uuid4().hex
        with closing(MetadataConnectionFactory(MetadataConfig.from_env(env))) as factory:
            with factory() as db:
                assert MetadataMigrator(migration_history()[:80]).migrate(db) == 80
            with factory() as db, db.cursor() as cursor:
                cursor.execute(
                    """INSERT INTO schemii.workspaces (id, owner_id, name, revision)
                       VALUES (%s, 'user_schemii_connection_pool', 'Prior design', 7)""",
                    (existing,),
                )
        with application(origin, env) as (admin, user, factory):
            with factory() as db, db.cursor() as cursor:
                cursor.execute(
                    "SELECT name, revision, portable_warnings FROM schemii.workspaces WHERE id = %s",
                    (existing,),
                )
                assert cursor.fetchone() == dict(name="Prior design", revision=7, portable_warnings=[])
            yield admin, user, root, login


def reopen(request, source, revision, *, check_deletion=False):
    def export(path, current):
        body = dict(format="schemii_portable", expectedDesignRevision=current)
        return request("POST", path + "/design/exports", body)["content"]

    original = request("GET", source + "/design")
    file = dict(content=export(source, revision), name="Detached copy")
    base = WORKSPACES + "/design-import"
    preview = request("POST", base + "/review", file)
    assert preview["designRevision"] == revision
    assert preview["fingerprint"] == original["fingerprint"]
    body = dict(**file, reviewDigest=preview["reviewDigest"], confirm=True)
    saved = request("POST", base + "/confirm", body, 201)
    replay = request("POST", base + "/confirm", body, 409)
    assert replay["error"]["code"] == "design_already_imported"
    path = WORKSPACES + "/" + saved["id"]
    workspace = request("GET", path)
    assert path != source and workspace["name"] == file["name"]
    assert all(workspace.get(key) is None for key in ("connectionId", "database", "namespace", "importSummary"))
    assert workspace["portableWarnings"] == preview["warnings"]
    copy = request("GET", path + "/design")
    assert copy["revision"] == 1
    old, new = (item["content"]["tables"] for item in (original, copy))
    assert old and [table["name"] for table in old] == [table["name"] for table in new]
    assert {t["id"] for t in old}.isdisjoint(t["id"] for t in new)
    again = request("POST", base + "/review", dict(content=export(path, copy["revision"])))
    assert again["fingerprint"] == copy["fingerprint"]
    assert again["counts"] == preview["counts"]
    assert again["warnings"] == preview["warnings"]
    assert request("GET", source + "/design") == original
    if check_deletion:
        request("DELETE", path, status=204, params={"expectedRevision": saved["revision"]})
        replay = request("POST", base + "/confirm", body, 409)
        assert replay["error"]["code"] == "design_already_imported"
        request("GET", path, status=404)
        return None
    return path
