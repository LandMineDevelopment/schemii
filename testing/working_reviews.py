"""Working-copy requests, overlapping saves and approval evidence."""

import json
import sys
from contextlib import contextmanager
from time import monotonic
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from threading import Event
from unittest.mock import patch

COPIES = "/schemii/working-copies/"
DIAGRAMS = "/schemii/snapshot-workspaces"
REVIEWS = "/schemii/working-reviews/"
REGISTRY = "/admin/schemii-working-copies"


@contextmanager
def stage(timings, name):
    print(f"working fixture: {name}", file=sys.stderr, flush=True)
    start = monotonic()
    try:
        yield
    finally:
        timings[name] = round((monotonic() - start) * 1000, 3)
        print(f"completed {name} in {timings[name]} ms", file=sys.stderr, flush=True)


def batch(*rows):
    return dict(table="orders", columns=["id", "code"], rows=[
        [dict(storageClass="integer", value=str(key)), dict(storageClass="text", value=value)]
        for key, value in rows
    ])


class Reviews:
    def __init__(self, api, user, actor):
        self.api, self.user, self.actor = api, user, actor
        self.who = dict(actorId=actor)

    def opened(self, profile):
        body = dict(connectionId=profile["id"], expectedConnectionRevision=profile["revision"])
        return self.api(self.user, "POST", DIAGRAMS, body)["workspace"]

    @staticmethod
    def source(workspace):
        return dict(expectedRevision=workspace["revision"], sourceFingerprint=workspace["fingerprint"])

    def design(self, profile, table="parts", columns="title TEXT NOT NULL, memo TEXT"):
        workspace = self.opened(profile)
        sql = f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, {columns})"
        body = dict(**self.source(workspace), edits=[dict(kind="table", name=table, sql=sql)])
        saved = self.api(self.user, "PUT", DIAGRAMS + "/" + workspace["id"] + "/design", body)
        assert saved["saved"] and saved["sourceFingerprint"] == workspace["fingerprint"]
        assert datetime.fromisoformat(saved["updatedAt"]) >= datetime.fromisoformat(workspace["updatedAt"])
        return dict(workspace, revision=saved["revision"], updatedAt=saved["updatedAt"])

    def review(self, workspace, data=None, error=None):
        path = DIAGRAMS + "/" + workspace["id"] + "/working/review"
        request = dict(**self.who, **self.source(workspace), operation="migration_apply")
        if data is not None:
            request.update(operation="bulk_import", batch=data)
        result = self.api(self.user, "POST", path, request, error[0] if error else 200)
        if error:
            assert result["error"]["code"] == error[1]
            return
        assert result["workspaceId"] == workspace["id"] and result["revision"] == workspace["revision"]
        assert result["operation"] == request["operation"] and result["destructive"] is (data is None)
        if data is not None:
            assert result["table"] == data["table"] and result["columns"] == data["columns"]
            assert result["rows"] == len(data["rows"])
        return result

    def apply(self, plan, outcome=None, data=None, *, error=None, confirmed=None, replay=False):
        path = REVIEWS + plan["reviewId"]
        approval = dict(**self.who, digest=plan["digest"], confirmed=plan["destructive"])
        if data is not None:
            approval["batch"] = data
        if confirmed is not None:
            approval["confirmed"] = confirmed
        result = self.api(self.user, "POST", path + "/apply", approval, error[0] if error else 200)
        if error:
            assert result["error"]["code"] == error[1]
            return
        expected = dict(operationId=plan["reviewId"], outcome=outcome,
                        refreshBaseline=outcome == "committed" and plan["destructive"])
        assert result == expected
        if replay:
            assert self.api(self.user, "POST", path + "/status", self.who) == expected
            assert self.api(self.user, "POST", path + "/apply", approval) == expected

    def rows(self, profile, table, columns, expected):
        body = dict(**self.who, revision=profile["revision"], table=table, offset=0, limit=10)
        result = self.api(self.user, "POST", COPIES + profile["id"] + "/browse", body)
        assert result["columns"] == columns and not result["hasMore"]
        assert [[cell["value"] for cell in row] for row in result["rows"]] == expected

    def permissions(self, target, expected):
        choices = self.api(self.user, "GET", "/connections/discovery?product=schemii")["connections"]
        selected, = (p for p in choices if p["profile"]["id"] == target["id"])
        writes = {"update_row", "migration_review", "migration_apply", "bulk_import", "ai_write"}
        assert selected["available"] and writes.intersection(selected["actions"]) == expected
        assert selected["canReview"] == ("migration_review" in expected)

    def apply_role(self, admin, target, *, assistant=False):
        rights = grant([target], updates=False, changes=True, apply=True)["direct_access"]
        if assistant:
            rights["connections"][0].update(allow_ai=True, allow_ai_write=True)
        role = dict(name="Apply", user_ids=[self.actor], **rights)
        return self.api(admin, "POST", "/admin/roles", role, 201)

    def revoke_role(self, admin, role, target):
        self.api(admin, "DELETE", "/admin/roles/" + role["id"], status=204)
        self.api(admin, "PATCH", "/admin/accounts/" + self.actor, grant([target], updates=False, imports=True))

    def verify_rebuild(self, factory, target, saved, plan):
        checkpoint(factory, plan, "committed", True)
        self.rows(target, "parts", ["id", "title", "memo"], [["3", "élan", None], ["9", "old", None]])
        fresh = self.opened(target)
        assert fresh["id"] != saved["id"] and fresh["fingerprint"] != saved["fingerprint"]
        return fresh

    def assistant(self, target, plan):
        """A scripted personal provider can request an exact, separately approved rebuild."""
        path = "/schemii/workspaces"
        workspace = self.api(self.user, "POST", path, {"name": "Assistant host"}, 201)
        path += "/" + workspace["id"]
        chats = path + "/ai/chats"
        revision = self.api(self.user, "GET", path + "/design")["revision"]
        modes = {"workspace.catalog": "automatic", "migration.apply": "automatic"}
        provider = AssistantFixture(target)
        with patch.object(self.user.app.state.ai_service, "runtime", provider):
            body = dict(providerId="openai", modelId="fixture", capabilities=dict(actionModes=modes))
            chat = self.api(self.user, "POST", chats, body, 201)
            path = "/schemii/ai/chats/" + chat["id"]
            source = dict(connectionId=target["id"])
            message = dict(expectedChatRevision=chat["revision"], expectedDesignRevision=revision, workingSource=source)
            review = {key: plan[key] for key in ("reviewId", "workspaceId", "revision", "digest")}
            stale = dict(source, review=dict(review, revision=review["revision"] - 1))
            request = dict(message, text="Request stale rebuild", workingSource=stale)
            self.api(self.user, "POST", path + "/messages", request, 202)
            page = self.api(self.user, "GET", path + "/activity?view=snapshot")
            assert page["status"] == "failed" and not page["proposals"] and not page["operations"]
            assert any(e["kind"] == "error" and e["payload"]["code"] == "permission_changed" for e in page["events"])
            self.api(self.user, "POST", path + "/messages", dict(text="Inspect", **message), 202)
            assert provider.round == 2 and self.api(self.user, "GET", path)["status"] == "idle"
            source["review"] = review
            status = REVIEWS + plan["reviewId"] + "/status"
            unresolved = dict(operationId=plan["reviewId"], outcome="uncertain", refreshBaseline=False)
            other = self.api(self.user, "POST", chats, body, 201)
            self.conflicted_approval(other, message, status, unresolved)
            assert provider.round == 3

            decision, approval, lookup = self.request_rebuild(chat, message)
            self.api(self.user, "POST", decision, dict(approval, proposalDigest="0" * 64), 409)
            self.api(self.user, "POST", decision, dict(approval, confirmed=False), 422)
            # Rejected confirmation left the proposal pending. Status cannot submit it.
            self.check_approval(status, lookup, unresolved, "pending")
            print("working fixture: confirmed approval", file=sys.stderr, flush=True)
            receipt = self.api(self.user, "POST", decision, approval, 201)
            assert receipt["status"] == "succeeded" and provider.round == 4
            assert self.api(self.user, "POST", status, lookup) == dict(
                operationId=plan["reviewId"], outcome="committed", refreshBaseline=True)
            page = self.api(self.user, "GET", path + "/activity?view=snapshot")
            assert page["status"] == "idle" and any("rebuild committed" in r["text"] for r in page["responses"])
            return path

    def request_rebuild(self, chat, message):
        path = "/schemii/ai/chats/" + chat["id"]
        request = dict(message, expectedChatRevision=chat["revision"], text="Request rebuild")
        self.api(self.user, "POST", path + "/messages", request, 202)
        proposals = self.api(self.user, "GET", path + "/proposals")["proposals"]
        pending, = (p for p in proposals if p["status"] == "pending")
        review = request["workingSource"]["review"]
        assert pending["destructive"] and pending["details"]["args"]["review"] == review
        approval = dict(expectedChatRevision=chat["revision"], expectedProposalRevision=pending["revision"],
                        proposalDigest=pending["digest"], confirmed=True)
        decision = path + "/proposals/" + pending["id"] + "/executions"
        attempt = dict(chatId=chat["id"], proposalId=pending["id"], workspaceId=review["workspaceId"])
        return decision, approval, dict(**self.who, approval=attempt)

    def conflicted_approval(self, chat, message, status, unresolved):
        print("working fixture: conflicting approval", file=sys.stderr, flush=True)
        decision, approval, lookup = self.request_rebuild(chat, message)
        review = message["workingSource"]["review"]
        store = self.user.app.state.services.workspaces
        read = store.get_snapshot_design

        def changed(owner_id, workspace_id, **options):
            state = read(owner_id, workspace_id, **options)
            if owner_id != self.actor or workspace_id != review["workspaceId"]:
                return state
            # Only this approval sees another tab's newer revision.
            assert state.workspace.revision == review["revision"]
            newer = replace(state.workspace, revision=review["revision"] + 1)
            return replace(state, workspace=newer)

        with patch.object(store, "get_snapshot_design", changed):
            result = self.api(self.user, "POST", decision, approval, 409)
        assert result["error"]["code"] == "workspace_conflict"
        assert result["error"]["details"]["currentRevision"] == review["revision"] + 1
        self.check_approval(status, lookup, unresolved, "not_applied")
        assert self.api(self.user, "POST", status, self.who) == unresolved

    def check_approval(self, status, lookup, unresolved, expected):
        assert self.api(self.user, "POST", status, lookup) == dict(unresolved, approvalStatus=expected)
        wrong = dict(lookup["approval"], proposalId="prop_" + "0" * 32)
        assert self.api(self.user, "POST", status, dict(**self.who, approval=wrong)) == unresolved

    def revoked_attachment(self, path, plan):
        page = self.api(self.user, "GET", path + "/activity?view=snapshot")
        assert page["status"] == "idle" and page["messages"] and not page["responses"]
        assert any(item["text"] == "Request rebuild" for item in page["messages"])
        assert all(not p["details"] for p in page["proposals"])
        assert all(op.get("resultSummary") is None for op in page["operations"])
        assert plan["reviewId"] not in str(page) and "rebuild committed" not in str(page)


def check_dialect(profile, context):
    from schemii.common.backends.registry import dialect, file_namespace

    engine, version = profile["backend"], profile["profileVersion"]
    codec = dialect(engine, version)
    assert context == dict(engine=engine, version=version, namespace=file_namespace(engine, version),
                           identifierExample=codec.quote_identifier("Order Detail"),
                           escapedIdentifierExample=codec.quote_identifier('Size "XL"'))


class AssistantFixture:
    def __init__(self, target):
        self.target, self.round = target, 0

    def status(self, owner):
        return {"providers": [{"id": "openai", "available": True, "models": [{"id": "fixture", "status": "active"}]}]}

    def run(self, owner, turn, provider, model, system, prompt, tools, **options):
        from schemii.common.ai.pi import PiReply

        catalog, apply = "schemii_working_catalog", "schemii_apply_working_review"
        offered = {item["name"] for item in tools}
        assert options["is_authorized"]() and "Assistant host" not in system
        context = json.loads(system.split("\nCONTEXT ")[1])
        assert "One attached working copy" in context.pop("scope")
        check_dialect(self.target, context)
        if prompt == "Request stale rebuild":
            assert offered == {catalog}
            return self.request(provider, model, apply)
        self.round += 1
        assert offered == ({catalog, apply} if self.round in (3, 4) else {catalog})
        if self.round == 2:
            content = options["messages"][-1]["content"][0]["text"]
            assert "parts" in content
            assert "élan" not in content and "reviewId" not in content
            return PiReply("Done", ())
        return self.request(provider, model, catalog if self.round == 1 else apply)

    @staticmethod
    def request(provider, model, name):
        from schemii.common.ai.pi import PiReply

        message = dict(role="assistant", provider=provider, model=model,
                       content=[dict(type="toolCall", id="request", name=name, arguments={})])
        return PiReply("", ((name, {}),), message, ("request",))


def checkpoint(factory, plan, outcome, approval):
    with factory() as connection, connection.cursor() as cursor:
        cursor.execute("""
            SELECT o.*, a.confirmed, a.approved_at, w.revision AS saved_revision, w.fingerprint
            FROM schemii.working_outcomes o
            JOIN schemii.snapshot_workspaces w ON w.id = o.workspace_id AND w.owner_id = o.actor_id
            LEFT JOIN schemii.working_approvals a USING (operation_id)
            WHERE o.operation_id = %s
        """, (plan["reviewId"],))
        row, = cursor.fetchall()
    assert row["outcome"] == outcome and row["operation"] == plan["operation"] and row["nonce"]
    assert row["review_digest"] == plan["digest"] and row["workspace_id"] == plan["workspaceId"]
    assert row["claimed_at"] and row["saved_revision"] == plan["revision"]
    assert row["started_digest"] and row["intended_digest"] and row["started_digest"] != row["intended_digest"]
    assert row["confirmed"] is approval and bool(row["approved_at"]) == (approval is not None)
    return row


def overlapping_save(editor, before, saved):
    from schemii.schemii.working_claims import WorkingClaim

    ready, release = Event(), Event()
    reserve = WorkingClaim.reserve

    def pause(*args, **kwargs):
        nonce = reserve(*args, **kwargs)  # The real transaction committed and returned its connection.
        ready.set()
        assert release.wait(5)
        return nonce

    other = editor.change(before, "competing")
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with patch.object(WorkingClaim, "reserve", pause):
                writer = pool.submit(editor.save, saved, "committed")
                writer.add_done_callback(lambda _: ready.set())
                assert ready.wait(5)
                if writer.done():
                    writer.result()
                    raise AssertionError("writer completed before the reservation barrier")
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


def grant(profiles, *, updates=True, changes=False, apply=False, imports=False):
    connections = [dict(owner_id=p["ownerId"], connection_id=p["id"],
                        allow_authoring=True, allow_row_updates=updates,
                        allow_schema_changes=changes, allow_schema_apply=apply, allow_import=imports) for p in profiles]
    return dict(direct_access=dict(capabilities=["schemii:access"], connections=connections))


def register(api, admin, writable):
    return api(admin, "POST", REGISTRY, dict(writableId=writable), 201)


def resources(api, admin):
    choices = api(admin, "GET", REGISTRY + "/available")["workingCopies"]
    return {p["label"]: p["writableId"] for p in choices}


def legacy_receipt(cursor):
    """Prior to 0083 a complete known v1 receipt could coexist with 0053 rows."""
    cursor.execute("""
        INSERT INTO schemii.working_outcomes
          (operation_id, actor_id, profile_id, revision, request_fingerprint, outcome,
           nonce, operation, store_id, writable_id, device, inode, birth)
        VALUES (gen_random_uuid(), 'linux61', 'work_' || repeat('4',32), 1,
                decode(repeat('a',64),'hex'), 'rolled_back', gen_random_uuid(), 'update_row',
                repeat('c',64), 'writable_' || repeat('d',32), 3, 12, '2025-02-03 04:05:06.000000000 +0000')
    """)


def upgraded_receipt(cursor):
    from unittest import TestCase

    from psycopg.errors import CheckViolation
    from schemii.common.backends import TargetIdentity, TargetResource
    from schemii.common.backends.working import AndroidFile, AndroidObject, WorkingFile
    from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as owner
    from schemii.common.connections.operations import TargetBinding

    cursor.execute("""
        SELECT outcome, device, inode, birth, android_file
        FROM schemii.working_outcomes WHERE actor_id='linux61'
    """)
    assert cursor.fetchall() == [dict(outcome="rolled_back", device=3, inode=12,
                                     birth="2025-02-03 04:05:06.000000000 +0000", android_file=None)]
    resource = "writable_" + "d" * 32
    target = TargetIdentity(TargetResource("sqlite", (resource,)), owner, "work_" + "4" * 32, 1, "working")
    old = TargetBinding("linux61", "schemii", target)
    marked = AndroidFile("c" * 64, resource, AndroidObject("3", "10", "00000001", "a" * 64),
                         AndroidObject("3", "12", "00000002", "b" * 64))
    # The terminal v1 receipt alone must prevent reinterpreting the same ID.
    with TestCase().assertRaises(CheckViolation) as blocked, cursor.connection.transaction():
        record_file(cursor, old, marked)
    assert blocked.exception.diag.message_primary == "Working file binding changed"
    record_file(cursor, old, WorkingFile("c" * 64, resource, 3, 12, "2025-02-03 04:05:06.000000000 +0000"))


def record_file(db, binding, item):
    from uuid import uuid4
    from schemii.common.backends import TargetOperation
    from schemii.schemii.migrations.working_repository import WorkingReview

    plan = WorkingReview(uuid4(), binding, "sw_" + uuid4().hex, 1, "a" * 64, "b" * 64,
                         "author", TargetOperation.MIGRATION_APPLY, item, "c" * 64, None)
    db.execute("""
        INSERT INTO schemii.working_reviews (id, actor_id, workspace_id, digest, envelope)
        VALUES (%s,%s,%s,%s,%s::json)
    """, (plan.id, binding.actor_id, plan.workspace_id, plan.digest, plan.canonical().decode()))


def file_identities(factory, actor):
    """Synthetic native evidence only. Real disposable metadata, locks and receipts."""
    from secrets import token_hex
    from unittest import TestCase
    from uuid import uuid4

    from psycopg.errors import CheckViolation
    from schemii.common.backends import TargetIdentity, TargetOperation, TargetResource
    from schemii.common.backends.files import WorkingError
    from schemii.common.backends.working import AndroidFile, AndroidObject, WorkingFile, physical_key
    from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as owner
    from schemii.common.connections.operations import TargetBinding
    from schemii.common.metadata.working_identity import file_columns
    from schemii.schemii.working_claims import Receipt, ReservationBusy, WorkingClaim, require_clear

    def profile():
        resource, name = "writable_" + uuid4().hex, "work_" + uuid4().hex
        with factory() as db:
            saved = db.execute("""
                INSERT INTO metadata.postgres_connections
                    (id, owner_id, name, ownership, backend, writable_id)
                VALUES (%s, %s, %s, 'schemii', 'sqlite', %s) RETURNING revision
            """, (name, owner, name, resource)).fetchone()
        target = TargetIdentity(TargetResource("sqlite", (resource,)), owner, name, saved["revision"], "working")
        return TargetBinding(actor, "schemii", target)

    def writer(binding):
        receipt = Receipt(binding, uuid4(), TargetOperation.UPDATE_ROW, None, None)
        return WorkingClaim(factory, receipt, bytes(32), None, None), receipt

    binding, alias = profile(), profile()
    folder = AndroidObject("1", "2", "1234abcd", token_hex(32))
    database = AndroidObject("1", str(2**64 - 1), "00000001", token_hex(32))
    file = AndroidFile(token_hex(32), binding.identity.resource.parts[0], folder, database)
    moved = replace(file, resource=alias.identity.resource.parts[0], store=token_hex(32),
                    directory=replace(folder, inode="3", creationId=token_hex(32)))
    restored = replace(file, database=replace(database, creationId=token_hex(32)))
    assert physical_key(file) == physical_key(moved) != physical_key(restored)
    denied = TestCase().assertRaises
    write, receipt = writer(binding)
    nonce = write.reserve(binding, receipt.operation, file)
    with factory() as db, db.cursor() as cursor:
        cursor.execute("""SELECT birth, android_file, schemii.working_file_key(device,inode,birth,android_file) AS key
                          FROM schemii.working_outcomes WHERE operation_id=%s""", (receipt.operation_id,))
        assert cursor.fetchone() == dict(birth=None, android_file=json.loads(file_columns(file)[3]),
                                        key=physical_key(file))
        with denied(WorkingError):
            require_clear(cursor, (moved,))
        with denied(WorkingError):
            require_clear(cursor, (restored,))
        require_clear(cursor, (replace(moved, database=restored.database),))
    conflict, other = writer(alias)
    with denied(ReservationBusy):
        conflict.reserve(alias, other.operation, moved)
    assert other.lookup(factory) == "busy"
    with denied(WorkingError):
        write.started(restored, token_hex(32))
    write.started(file, token_hex(32))
    write.committing(file, token_hex(32))
    with factory() as db, db.cursor() as cursor:
        write.pin(cursor)
    write.committed(file, nonce)
    assert write.finish("committed") == receipt.lookup(factory) == "committed"
    # An initial refusal cannot bind an alias. A reserved invocation still
    # binds its evidence when native contention later makes it finish busy.
    real, active = writer(alias)
    real.reserve(alias, active.operation, replace(moved, database=restored.database))
    real.rolled_back()
    assert real.finish("busy") == active.lookup(factory) == "busy"
    changed, rejected = writer(alias)
    with denied(WorkingError):
        changed.reserve(alias, rejected.operation, moved)
    assert rejected.lookup(factory) is None
    # No unresolved collision now. The durable binding still prevents recycling.
    for invalid in (restored, replace(file, directory=moved.directory), replace(file, store=moved.store),
                    WorkingFile(file.store, file.resource, 1, 4, "2024-01-01 00:00:00 +0000")):
        stale, attempt = writer(binding)
        with denied(WorkingError):
            stale.reserve(binding, attempt.operation, invalid)
        assert attempt.lookup(factory) is None
    with factory() as db:
        record_file(db, binding, file)
        with denied(CheckViolation), db.transaction():
            record_file(db, binding, restored)
        dev, ino, _, value = file_columns(file)
        for birth, raw in (("-", value), (None, "{}"), (None, value.replace('"version":2', '"version":3')),
                           (None, value.replace('"generation":"00000001"', '"generation":null'))):
            with denied(CheckViolation), db.transaction():
                db.execute("""
                    INSERT INTO schemii.working_outcomes
                      (operation_id,actor_id,profile_id,revision,request_fingerprint,outcome,nonce,operation,
                       store_id,writable_id,device,inode,birth,android_file)
                    VALUES(gen_random_uuid(),%s,%s,1,%s,'busy',gen_random_uuid(),'update_row',%s,%s,%s,%s,%s,%s::jsonb)
                """, (actor, binding.identity.profile_id, bytes(32), file.store, file.resource, dev, ino, birth, raw))
