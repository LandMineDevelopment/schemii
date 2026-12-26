"""One public contract per provider. Run only inside the disposable launcher fixture."""

import json
import os
import traceback
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from runpy import run_path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase

from fastapi.testclient import TestClient
from sqlglot import exp

from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.budgets import ReadCancellation
from schemii.common.backends.console import ConsoleStatementValidationError
from schemii.common.backends.ddl import DDLRequest
from schemii.common.backends.design import DefinitionEdit, DesignColumn
from schemii.common.backends.errors import ConsoleCancelledError, ConsoleQueryError
from schemii.common.backends.files import SnapshotReadError, WorkingError
from schemii.common.backends.results import BrowseRequest, RowPatch, Statement
from schemii.common.connections.operations import TargetChangedError
from schemii.common.connections.policy import ConnectionTargetForbiddenError as Forbidden
from schemii.common.connections.store import ConnectionNotFoundError

ORIGIN = "https://localhost:8001"
CAPS = ["schemii:access", "schemoo:access", "schemer:access", "schemer:author"]
ROWS = ((1, "one"), (2, "Café"), (3, "three"))
SELECT = Statement("SELECT id, title FROM notes ORDER BY id")
BASE = {Op.ASSIGN_ROLE, Op.TEST_CONNECTION, Op.INSPECT_CATALOG, Op.BROWSE_ROWS}
SNAPSHOT = BASE | {Op.LIST_NAMESPACES, Op.CONSOLE_READ, Op.CSV_EXPORT}
WORKING = BASE | {Op.UPDATE_ROW}
SERVER = SNAPSHOT | {Op.INSPECT_READABLE, Op.EXPLAIN, Op.RAW_SESSION, Op.BULK_IMPORT,
                     Op.MODEL_READ, Op.REPORT_READ, Op.REPORT_EXPORT, Op.AI_READ, Op.AI_WRITE,
                     Op.MIGRATION_REVIEW, Op.MIGRATION_APPLY}
raises = TestCase().assertRaises


def api(client, method, path, body=None, status=200):
    response = client.request(method, "/api/v1" + path, json=body)
    assert response.status_code == status, (method, path, response.status_code)
    return response.json()


def check_demo(state, writer):
    run_path("/demo-fixture.py")  # Import only. Reset owns a separate database.
    demo = run_path("/prepare.py")
    with TemporaryDirectory() as directory:
        root = Path(directory)
        demo["write_private"](root / "writer", writer, create=True)
        payload = demo["request_payload"](root, "conformance", "writer", root / "writer")
    assert "PGHOSTADDR" not in os.environ
    os.environ["PGHOSTADDR"] = "127.0.0.1"  # Resolve demo-postgres inside this fixture only.
    try:
        saved = demo["provision"](payload, services=state.services, auth=state.auth)
        workspace = state.services.workspaces.get(saved["user_id"], saved["workspace_id"])
        assert workspace.connection_id == saved["connection_id"]
        payload["resources"] = saved
        assert demo["provision"](payload, services=state.services, auth=state.auth) == saved
    finally:
        del os.environ["PGHOSTADDR"]


def fixtures(admin, state):
    def add_column(document):
        edited = document.model_copy(deep=True)
        notes = next(t for t in edited.tables if t.name == "notes")
        notes.columns.append(DesignColumn(id="col_" + "a" * 32, name="memo", data_type="text"))
        return edited

    def server(role, password):
        body = dict(name=role, host="127.0.0.1", database="conformance", username=role,
                    password=password, sslMode="disable")
        return api(admin, "POST", "/admin/schemii-connections", body, 201)

    def register(path, collection, *fields):
        item, = api(admin, "GET", path + "/available")[collection]
        return api(admin, "POST", path, {k: item[k] for k in fields}, 201)

    writer, reader = Path("/run/logins").read_text().splitlines()
    check_demo(state, writer)
    yield ("postgresql", "public", "server", server("reader", reader), server("writer", writer),
           SERVER, SERVER, add_column, 4)
    snapshot = register("/admin/schemii-snapshots", "snapshots", "snapshotId", "generation")
    copy = register("/admin/schemii-working-copies", "workingCopies", "writableId")
    sql = "CREATE TABLE notes(id INTEGER PRIMARY KEY, title TEXT NOT NULL, memo TEXT)"
    edit = DefinitionEdit(kind="table", name="notes", sql=sql)
    yield ("sqlite", "main", "read_only", snapshot, copy, SNAPSHOT, WORKING, lambda _: (edit,), 2)


@contextmanager
def refusal(errors, *codes):
    with raises(errors) as result:
        yield
    assert result.exception.code in codes


class BeforeDelivery(ReadCancellation):
    """Run a check while the completed statement still owns its permit."""
    releases = 0

    @contextmanager
    def attach(self, interrupt):
        with super().attach(interrupt):
            yield
            self.check()
        self.releases += 1


def exercise(state, admin, user, timings, engine, namespace, reader_mode, reader, writer, reads, writes, edit, slots):
    @contextmanager
    def case(name, op=None, policy=reads, *, product=False):
        assert name not in timings
        start, expected = monotonic(), nullcontext()
        if op and op not in policy:
            expected = raises(ConnectionNotFoundError) if product else refusal(Forbidden, "target_operation_unsupported")
        try:
            with expected:
                yield
        finally:
            timings[name] = round((monotonic() - start) * 1000, 3)

    def access(*profiles):
        grants = [dict(owner_id=p["ownerId"], connection_id=p["id"], allow_authoring=True,
                       allow_row_updates=p is writer and Op.UPDATE_ROW in writes) for p in profiles]
        return dict(direct_access=dict(capabilities=CAPS, connections=grants))

    full = access(reader, writer)
    login = dict(username=engine + "-author", password=token_urlsafe())
    actor = api(admin, "POST", "/admin/accounts", dict(**login, display_name="Author", **full), 201)["id"]
    account = "/admin/accounts/" + actor
    probe = "/connections/" + reader["id"] + "/test"
    diagrams = "/schemii/snapshot-workspaces"

    def discover(*granted):
        result = api(user, "GET", "/connections/discovery?product=schemii")
        assert result["actorId"] == actor
        choices = result["connections"]
        assert sorted(c["profile"]["id"] for c in choices) == sorted(p["id"] for p in granted)
        return {c["profile"]["id"]: c for c in choices}

    with case("wrong-password"):
        api(user, "POST", "/auth/login", dict(login, password=token_urlsafe()), 401)
        assert not user.cookies.get(COOKIE)
    with case("login"):
        api(user, "POST", "/auth/login", login)
        me = api(user, "GET", "/auth/me")
        assert me["user"]["id"] == actor and not me["is_admin"] and set(me["capabilities"]) == set(CAPS)

    token = user.cookies[COOKIE]
    original = WriteSession(state.auth, token)

    def use(op, profile=reader, product="schemii", **checks):
        return state.services.connections.for_product(product).use_operation(
            actor, profile["id"], op, write_session=original, **checks)

    @contextmanager
    def session(op=Op.CONSOLE_READ, profile=reader, **checks):
        with use(op, profile, **checks) as target, target.adapter.session(namespace) as db:
            yield db

    for name, profile, policy in (("reader", reader, reads), ("writer", writer, writes)):
        with case(name + "-capabilities"), use(Op.TEST_CONNECTION, profile) as target:
            assert target.adapter.operations == policy and target.adapter.dialect.engine == engine
            assert target.adapter.test_connection().ok and target.binding.identity.profile_id == profile["id"]
            for operation in set(Op) - policy:
                with refusal(Forbidden, "target_operation_unsupported"), use(operation, profile):
                    raise AssertionError(operation)
    with case("namespace"), use(Op.LIST_NAMESPACES) as target:
        binding, dialect = target.binding, target.adapter.dialect
        assert namespace in {n.name for n in target.adapter.list_namespaces() if not n.system}
    with case("stale-revision"), raises(TargetChangedError), use(Op.TEST_CONNECTION, expected_revision=2):
        raise AssertionError
    with case("role-switch"), raises(TargetChangedError), use(Op.TEST_CONNECTION, writer, expected=binding):
        raise AssertionError
    with case("wrong-operation"), session() as db, refusal(Forbidden, "target_operation_forbidden"):
        db.inspect_catalog()
    with case("closed-session"), raises(TargetChangedError):
        db.execute((SELECT,))

    with case("schema-identity"):
        with session(Op.INSPECT_CATALOG) as db:
            schema = db.inspect_catalog()
        assert schema.identity == binding.identity and schema.namespace == namespace
        choice = discover(reader, writer)[reader["id"]]
        assert choice["available"] and "inspect_catalog" in choice["actions"]
        assert choice["mode"] == reader_mode and choice["database"] == schema.database
        request = dict(connectionId=reader["id"], expectedConnectionRevision=reader["revision"],
                       generation=choice["generation"])
        if reader_mode == "server":
            assert choice["namespace"] is None and choice["generation"] is None
            api(user, "POST", diagrams, request, 422)
            revoked = []
        else:
            assert choice["namespace"] == namespace and choice["generation"] == str(reader["generation"])
            opened = api(user, "POST", diagrams, request)
            saved = opened["workspace"]
            assert saved["connectionId"] == reader["id"] and saved["connectionRevision"] == reader["revision"]
            assert saved["namespace"] == namespace and saved["database"] == choice["database"]
            assert saved["mode"] == reader_mode and saved["generation"] == choice["generation"]
            assert saved["fingerprint"] == opened["catalog"]["fingerprint"] == schema.fingerprint
            path = diagrams + "/" + saved["id"]
            layout = dict(expectedRevision=1, tables=[dict(name="notes", x=42, y=-8)])
            moved = api(user, "PUT", path + "/layout", layout)
            assert moved["catalog"] == opened["catalog"]
            assert moved["tables"] == layout["tables"] and moved["workspace"]["revision"] == 2
            assert api(user, "POST", diagrams, request) == moved
            revoked = [dict(id=saved["id"], revision=2, access="revoked")]
    with case("columns"):
        notes = next(t for t in schema.tables if t.name == "notes")
        assert [(c.name, c.family, c.nullable) for c in notes.columns] == [
            ("id", "integer", False), ("title", "text", False)]
        assert notes.primary_key.columns == ("id",)
    with case("visibility", Op.INSPECT_READABLE), session(Op.INSPECT_READABLE) as db:
        readable = db.inspect_readable()
        assert readable.allowed_columns == {("notes", "id"), ("notes", "title")}
        visible = readable.visible()
        assert [t.name for t in visible.objects] == ["notes"] and not visible.evidence
    with case("codec"):
        restored = dialect.load_schema(dialect.dump_schema(schema))
        assert restored.fingerprint == schema.fingerprint and restored.objects == schema.objects

    for name, limit in (("first-browse", 2), ("complete-browse", 3)):
        with case(name), session(Op.BROWSE_ROWS) as db:
            page = db.browse(BrowseRequest("notes", limit=limit, schema=schema))
            assert page.has_more == (limit < len(ROWS))
            assert len(page.result.rows) == len(set(page.result.rows)) == limit and set(page.result.rows) <= set(ROWS)
    with session() as db:
        with case("null-duplicate-aliases"):
            result, = db.execute((Statement("SELECT NULL AS x, 7 AS x"),))
            assert [c.name for c in result.columns] == ["x", "x"] and result.rows == ((None, 7),)
        with case("quote"):
            sql = "SELECT 1 AS " + dialect.quote_identifier('a"b')
            assert db.execute((Statement(sql),))[0].columns[0].name == 'a"b'
        with case("invalid-bounds"), raises(ValueError):
            dialect.paginate(SELECT.sql, 1, -1)
        with case("paginate"):
            assert db.execute((Statement(dialect.paginate(SELECT.sql, 1, 1)),))[0].rows == ROWS[1:2]
        for name, sql in (("dml", "DELETE FROM notes"), ("stacked", "SELECT 1; DELETE FROM notes")):
            with case(name), refusal((ConsoleStatementValidationError, SnapshotReadError),
                                     "snapshot_denied", "console_statement_not_read_only"):
                db.execute((Statement(sql),))
        with case("bind-reuse"):
            literal = "O'Neil %_\\"
            p = exp.Placeholder(this="1")
            bound = dialect.compile(exp.select(p, p.copy()), (literal,))
            assert literal not in bound.sql and db.execute((bound,))[0].rows == ((literal, literal),)
    with case("explain", Op.EXPLAIN), session(Op.EXPLAIN) as db:
        assert db.explain(SELECT).rows
    for product, op in (("schemoo", Op.MODEL_READ), ("schemer", Op.REPORT_READ)):
        with case(op.value, op, product=True), session(op, product=product) as db:
            count = dialect.compile(exp.select(exp.func("COUNT", exp.Star())).from_("notes"))
            assert db.execute((count,))[0].rows == ((3,),)
    for op, profile, policy in ((Op.AI_READ, reader, reads), (Op.AI_WRITE, writer, writes)):
        with case(op.value, op, policy), use(op, profile) as target:
            assert target.binding.actor_id == actor and target.binding.identity.profile_id == profile["id"]

    with case("report-export", Op.REPORT_EXPORT, product=True):
        with session(Op.REPORT_EXPORT, product="schemer") as db:
            read = db.open_read((SELECT,), page_memory_bytes=4096)
        with closing(read), session(Op.REPORT_EXPORT, product="schemer") as db:
            assert read.page(0, 0, 2, session=db) == ROWS[:2]
            assert read.page(0, 2, 2, session=db) == ROWS[2:]
            assert read.export_page(0, 0, 3, session=db) == ROWS
    with case("cancel-started"):
        signal, start = BeforeDelivery(), monotonic()
        with refusal((ConsoleCancelledError, SnapshotReadError), "postgres_console_cancelled", "snapshot_cancelled"):
            with session(cancel=signal) as db:
                signal.check = db.cancel
                db.execute((SELECT,))
        assert signal.cancelled and signal.releases == 1 and monotonic() - start < 2
    def fill(remaining):
        signal = BeforeDelivery()
        signal.check = lambda: fill(remaining - 1) if remaining > 1 else None
        with session(cancel=signal) as db:
            assert db.execute((SELECT,))[0].rows == ROWS
        assert signal.releases == 1

    with case("reuse"):
        fill(slots)

    with case("restricted-transaction", Op.RAW_SESSION), session(Op.RAW_SESSION) as db:
        with closing(db.open_transaction()) as tx, raises(ConsoleQueryError) as error:
            tx.execute((Statement("DELETE FROM notes"),), session=db)
        assert error.exception.sqlstate == "42501"
    with case("edit", Op.UPDATE_ROW, writes):
        with session(Op.UPDATE_ROW, writer) as db:
            before = db.row("notes", "2")
            patch = RowPatch("notes", "2", before.schema_fingerprint, before.row_digest,
                             {"title": ("text", "new")})
            assert db.update_row(patch).row.result.rows == ((2, "new"),)
        with session(Op.UPDATE_ROW, writer) as db:
            assert db.row("notes", "2").result.rows == ((2, "new"),)
            with refusal(WorkingError, "working_stale"):
                db.update_row(patch)

    with case("design-import"), session(Op.INSPECT_CATALOG, writer) as db:
        live = db.inspect_catalog()
        source = dialect.import_design(live).document
        dialect.validate_design(source)
    with case("design-edit"):
        desired = dialect.edit_design(source, edit(source))
        assert "memo" in dialect.export_design(desired, "sql")
        assert "memo" not in dialect.export_design(source, "json")
    with case("review", Op.MIGRATION_REVIEW, writes), session(Op.MIGRATION_REVIEW, writer) as db:
        plan = db.plan_ddl(DDLRequest(live, source, desired))
        assert plan.steps and not plan.blockers and plan.catalog_fingerprint == live.fingerprint
    with case("reviewed-apply", Op.MIGRATION_APPLY, writes):
        with session(Op.MIGRATION_APPLY, writer) as db:
            started, intended = [], []
            result = db.apply_ddl(plan, lambda xid, identity: started.append(xid), intended.append)
            assert started == [result.transaction_id] and result.completed_step_count == len(plan.steps)
        with session(Op.CONSOLE_READ, writer) as db:
            statement = Statement("SELECT id, memo FROM notes ORDER BY id")
            assert db.execute((statement,))[0].rows == ((1, None), (2, None), (3, None))
            assert len(intended) == 1 and intended[0].fingerprint != live.fingerprint

    with case("stale-delivery"), raises(ConnectionNotFoundError), session() as db:
        assert db.execute((SELECT,))[0].rows == ROWS
        api(admin, "PATCH", account, access(writer))
    with case("reduction"):
        api(user, "POST", probe, status=404)
        discover(writer)
        assert api(user, "GET", diagrams + "?savedOnly=true")["workspaces"] == revoked
        if reader_mode != "server":
            api(user, "GET", path, status=404)
    with case("restoration"):
        api(admin, "PATCH", account, full)
        assert api(user, "POST", probe)["ok"]
        assert discover(reader, writer)[reader["id"]] == choice
        if reader_mode != "server":
            assert api(user, "GET", path) == moved
    with case("logout"):
        api(user, "POST", "/auth/logout")
        assert state.auth.authorize_session(token) is None
        api(user, "POST", probe, status=401)


if __name__ == "__main__":
    report = dict(suite="adapters", status="failed", timings_ms={})
    try:
        if not __debug__:
            raise RuntimeError("Assertions required")
        os.environ.update(SCHEMII_STORAGE_MODE="memory", SCHEMII_DEPLOYMENT_MODE="authenticated",
                          SCHEMII_AUTH_ENABLED="1", SCHEMII_TRUSTED_ORIGINS=ORIGIN,
                          SCHEMII_SETUP_TOKEN=token_urlsafe(), SCHEMII_TARGET_EGRESS_MODE="internal-only",
                          SCHEMII_ALLOWED_TARGET_HOSTS="127.0.0.1,demo-postgres")
        from schemii.main import app

        options = dict(base_url=ORIGIN, headers={"Origin": ORIGIN}, follow_redirects=False)
        with TestClient(app, **options) as admin, closing(TestClient(app, **options)) as user:
            body = dict(username="admin", display_name="Admin", password=token_urlsafe(),
                        setup_token=os.environ["SCHEMII_SETUP_TOKEN"])
            assert api(admin, "POST", "/auth/setup", body)["is_admin"]
            for engine, *fixture in fixtures(admin, app.state):
                assert engine not in report["timings_ms"]
                timings = report["timings_ms"][engine] = {}
                exercise(app.state, admin, user, timings, engine, *fixture)
        report["status"] = "passed"
    except Exception as error:
        frames = traceback.extract_tb(error.__traceback__)
        report.update(error=type(error).__name__, lines=[f.lineno for f in frames if f.filename == __file__])
    print(json.dumps(report))
    raise SystemExit(report["status"] != "passed")
