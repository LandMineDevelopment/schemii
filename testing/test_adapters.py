"""One public contract per provider. Run only inside the disposable launcher fixture."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from functools import partial
from pathlib import Path
from runpy import run_path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlglot import exp

import bulk_cancellation as bulk
import model_relationships as analytics
import working_claims
from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.budgets import ReadCancellation
from schemii.common.backends.console import ConsoleStatementValidationError
from schemii.common.backends.ddl import DDLRequest
from schemii.common.backends.design import DefinitionEdit, DesignColumn
from schemii.common.backends.errors import ConsoleCancelledError, ConsoleQueryError
from schemii.common.backends.files import SnapshotReadError
from schemii.common.backends.results import BrowseRequest, Statement
from schemii.common.connections.operations import TargetChangedError
from schemii.common.connections.policy import ConnectionTargetForbiddenError as Forbidden
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.query_executions.activity import report_progress
from schemii.common.query_executions.cancellation import QueryCancellationRegistry

ORIGIN = "https://localhost:8001"
CAPS = ["schemii:access", "schemoo:access", "schemer:access", "schemer:author"]
ROWS = ((1, "one"), (2, "Café"), (3, "three"))
SELECT = Statement("SELECT id, title FROM notes ORDER BY id")
SNAPSHOT = {Op.ASSIGN_ROLE, Op.TEST_CONNECTION, Op.INSPECT_CATALOG, Op.BROWSE_ROWS,
            Op.LIST_NAMESPACES, Op.INSPECT_READABLE, Op.CONSOLE_READ, Op.CSV_EXPORT, Op.EXPLAIN, Op.MODEL_READ,
            Op.REPORT_READ, Op.REPORT_EXPORT, Op.AI_READ}
WORKING = SNAPSHOT | {Op.UPDATE_ROW, Op.MIGRATION_REVIEW, Op.MIGRATION_APPLY, Op.BULK_IMPORT}
SERVER = SNAPSHOT | {Op.RAW_SESSION, Op.BULK_IMPORT, Op.AI_WRITE, Op.MIGRATION_REVIEW, Op.MIGRATION_APPLY}
raises = TestCase().assertRaises


def api(client, method, path, body=None, status=200, *, params=None):
    response = client.request(method, "/api/v1" + path, json=body, params=params)
    assert response.status_code == status, (method, path, response.status_code)
    return response.json() if status != 204 else None


def check_demo(state, writer):
    run_path("/demo-fixture.py")  # Import only. Reset owns a separate database.
    demo = run_path("/prepare.py")
    with TemporaryDirectory() as directory:
        root = Path(directory)
        demo["write_private"](root / "writer", writer, create=True)
        payload = demo["request_payload"](root, "conformance", "writer", root / "writer")
    assert "PGHOSTADDR" not in os.environ
    with patch.dict(os.environ, PGHOSTADDR="127.0.0.1"):  # Resolve demo-postgres only here.
        saved = demo["provision"](payload, services=state.services, auth=state.auth)
        workspace = state.services.workspaces.get(saved["user_id"], saved["workspace_id"])
        assert workspace.connection_id == saved["connection_id"]
        payload["resources"] = saved
        assert demo["provision"](payload, services=state.services, auth=state.auth) == saved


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
        item, = (p for p in api(admin, "GET", path + "/available")[collection] if p["label"] == "Notes")
        return api(admin, "POST", path, {k: item[k] for k in fields}, 201)

    writer, reader = Path("/run/logins").read_text().splitlines()
    check_demo(state, writer)
    yield ("postgresql", "public", "server", server("reader", reader), server("writer", writer),
           SERVER, SERVER, add_column, 4, None)
    snapshot = register("/admin/schemii-snapshots", "snapshots", "snapshotId", "generation")
    copy = register("/admin/schemii-working-copies", "workingCopies", "writableId")
    sql = "CREATE TABLE notes(id INTEGER PRIMARY KEY, title TEXT NOT NULL, memo TEXT)"
    edit = DefinitionEdit(kind="table", name="notes", sql=sql)
    yield ("sqlite", "main", "read_only", snapshot, copy, SNAPSHOT, WORKING, lambda _: (edit,), 2, working_claims.check_edit)


@contextmanager
def refusal(errors, *codes):
    with raises(errors) as result:
        yield
    assert result.exception.code in codes


class ObservedCancellation(ReadCancellation):
    """Count signals and detachments while forwarding the real native interrupt."""
    interrupts = releases = 0

    @contextmanager
    def attach(self, interrupt):
        def stop():
            self.interrupts += 1
            interrupt()
        try:
            with super().attach(stop):
                yield
        finally:
            self.releases += 1


def exercise(state, admin, user, timings, engine, namespace, reader_mode, reader, writer, reads, writes, edit, slots, reviewed):
    @contextmanager
    def case(name, op=None, policy=reads):
        assert name not in timings
        start = monotonic()
        expected = nullcontext() if op is None or op in policy else refusal(Forbidden, "target_operation_unsupported")
        try:
            with expected:
                yield
        finally:
            timings[name] = round((monotonic() - start) * 1000, 3)

    def access(*profiles):
        grants = [dict(owner_id=p["ownerId"], connection_id=p["id"], allow_authoring=True,
                       allow_analytics=reader_mode != "server", allow_ai=reader_mode != "server",
                       allow_row_updates=p is writer and Op.UPDATE_ROW in writes,
                       **(working_claims.FILE_GRANTS if reviewed and p is writer else {})) for p in profiles]
        return dict(direct_access=dict(capabilities=CAPS, connections=grants))

    full = access(reader, writer)
    login = dict(username=engine + "-author", password=token_urlsafe())
    actor = api(admin, "POST", "/admin/accounts", dict(**login, display_name="Author", **full), 201)["id"]
    set_access = partial(api, admin, "PATCH", "/admin/accounts/" + actor)
    probe = "/connections/" + reader["id"] + "/test"
    diagrams = working_claims.DIAGRAMS

    def discover(*granted, product="schemii"):
        result = api(user, "GET", "/connections/discovery?product=" + product)
        assert result["actorId"] == actor
        assert sorted(c["profile"]["id"] for c in result["connections"]) == sorted(p["id"] for p in granted)
        return {c["profile"]["id"]: c for c in result["connections"]}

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

    def retained(op, product, statement, profile=reader):
        open_session = partial(session, op, profile, product=product)
        analytics.check_retained(open_session, statement, ObservedCancellation(), ROWS, reader_mode, op)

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
        sources = discover(reader, writer)
        choice = sources[reader["id"]]
        if reviewed:
            working_claims.check_memory(sources[writer["id"]])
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
    with case("visibility", Op.INSPECT_READABLE), session(Op.INSPECT_READABLE, product="schemoo") as db:
        visible = analytics.check_readable(db.inspect_readable(), namespace, reader["id"])
    with case("codec"):
        restored = dialect.load_schema(dialect.dump_schema(schema))
        assert restored.fingerprint == schema.fingerprint and restored.objects == schema.objects
        assert restored.relationships == schema.relationships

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
            retained(Op.CONSOLE_READ, "schemii", SELECT, writer)
        for name, sql in (("dml", "DELETE FROM notes"), ("stacked", "SELECT 1; DELETE FROM notes")):
            with case(name), refusal((ConsoleStatementValidationError, SnapshotReadError),
                                     "snapshot_denied", "console_statement_not_read_only"):
                db.execute((Statement(sql),))
        with case("bind-reuse"):
            literal = "O'Neil %_\\"
            p = exp.Placeholder(this="1")
            bound = dialect.compile(exp.select(p, p.copy()), (literal,))
            assert literal not in bound.sql and db.execute((bound,))[0].rows == ((literal, literal),)
    with case("explain", Op.EXPLAIN):
        condition = exp.LTE(this=exp.column("id"), expression=exp.Placeholder(this="1"))
        query = exp.select("id", "title").from_("notes").where(condition)
        ordered = query.order_by("title")  # No title index. The generated read requires bounded scratch.
        generated = dialect.compile(ordered, (2,), catalog_fingerprint=visible.fingerprint)
        assert generated.purpose == "analytics" and generated.parameters == (2,)
        assert generated.engine == engine and generated.dialect_version == dialect.version
        assert generated.catalog_fingerprint == visible.fingerprint
        # A scoped check for one operation cannot supply the other half of a plan grant.
        connections = state.services.connections
        models = connections.for_product("schemoo")
        for op in (Op.MODEL_READ, Op.EXPLAIN):
            check = partial(models.check_operation, actor, reader["id"], op)
            with connections.use_checked_operation(check, op) as target, target.adapter.session(namespace) as db:
                with refusal(Forbidden, "target_operation_forbidden"):
                    db.explain(generated)
        with session(Op.EXPLAIN) as db:
            ordinary = dialect.compile(query, (2,))
            plan = db.explain(ordinary)
            assert dialect.supports_analyze is (reader_mode == "server")
            if dialect.supports_analyze:
                assert "Node Type" in plan.rows[0][0][0]["Plan"]
                assert "Actual Rows" in db.explain(ordinary, analyze=True).rows[0][0][0]["Plan"]
            else:
                assert [c.name for c in plan.columns] == ["id", "parent", "notused", "detail"]
                assert plan.rows and all(row[3] for row in plan.rows)
                with refusal(Forbidden, "target_operation_unsupported"):
                    db.explain(ordinary, analyze=True)
        with session(Op.MODEL_READ, product="schemoo", also=(Op.EXPLAIN,)) as db:
            read = db.open_read((generated,), page_memory_bytes=16384, explain_analyze=False)
        with closing(read), session(Op.MODEL_READ, product="schemoo") as db:
            result, = read.results
            assert result.command == "EXPLAIN" and not result.rows and result.row_count
            assert len(read.page(0, 0, result.row_count, session=db)) == result.row_count
            with raises(TargetChangedError):
                db.execute((dialect.compile(ordered, (2,), catalog_fingerprint="0" * 64),))
    for product, op in (("schemoo", Op.MODEL_READ), ("schemer", Op.REPORT_READ)):
        with case(op.value, op):
            copied = Statement(generated.sql, generated.parameters)
            with session(op, product=product) as db:
                with refusal(Forbidden, "target_operation_forbidden"):
                    db.execute((copied,))
                assert db.execute((generated,))[0].rows == (ROWS[1], ROWS[0])
            if op == Op.MODEL_READ:
                with session(Op.INSPECT_READABLE, writer, product=product) as db:
                    fingerprint = analytics.check_readable(db.inspect_readable(), namespace, writer["id"]).fingerprint
                count = exp.select(exp.func("COUNT", exp.Star())).from_("notes")
                batch = (dialect.compile(ordered, (2,), catalog_fingerprint=fingerprint),
                         dialect.compile(count, catalog_fingerprint=fingerprint))
                with session(op, writer, product=product) as db:
                    page, total = db.execute(batch)
                    assert page.rows == (ROWS[1], ROWS[0]) and total.rows == ((len(ROWS),),)
                if reader_mode != "server":
                    with session() as db, refusal(SnapshotReadError, "snapshot_denied"):
                        db.execute((copied,))
    for op, profile, policy in ((Op.AI_READ, reader, reads), (Op.AI_WRITE, writer, writes)):
        with case(op.value, op, policy), use(op, profile) as target:
            assert target.binding.actor_id == actor and target.binding.identity.profile_id == profile["id"]
    analytics.check_calendar(case, session, dialect, visible.fingerprint, reader_mode)
    with case("report-export", Op.REPORT_EXPORT):
        rows = exp.select("id", "title").from_("notes").order_by("id")
        retained(Op.REPORT_EXPORT, "schemer", dialect.compile(rows, catalog_fingerprint=visible.fingerprint))

    with case("saved-model"):
        sources = discover(reader, writer, product="schemoo")
        model, catalog = analytics.check_model(api, user, namespace, reader["id"], sources, reader_mode)
    with case("assistant-catalog"):
        tool = partial(analytics.tool_catalog, state.services, actor, namespace, reader["id"])
        analytics.check_tool(catalog, tool())
    with closing(TestClient(user.app, base_url=ORIGIN, headers={"Origin": ORIGIN})) as viewer:
        analytics.check_reports(case, api, admin, user, viewer, model, reader, reader_mode != "server")

    cancelled = partial(refusal, (ConsoleCancelledError, SnapshotReadError), "postgres_console_cancelled", "snapshot_cancelled")
    with case("cancel-started"):
        turns, key = QueryCancellationRegistry(), (actor, "chat", "turn")
        pending = ObservedCancellation()

        def approval():
            # Stop from a different thread while admission is waiting on this approval.
            pool.submit(turns.cancel, *key).result(timeout=2)
            assert pending.cancelled and pending.releases == 0

        with ThreadPoolExecutor(max_workers=1) as pool, turns.scope(*key):
            with cancelled(), use(Op.CONSOLE_READ, cancel=pending, check_access=approval):
                raise AssertionError("Stopped operation admitted")
            assert pending.cancelled

        with session() as db, cancelled():
            db.open_read((SELECT,), page_memory_bytes=4096, on_started=lambda lease: False)

        if reader_mode == "server":
            def slow_read():
                with turns.scope(*key), cancelled(), session(cancel=signal) as slow:
                    slow.execute((bulk.SLEEP,))

            signal = ObservedCancellation()
            with ThreadPoolExecutor(max_workers=1) as pool, session() as db:
                future = pool.submit(slow_read)
                deadline = monotonic() + 2
                bulk.wait_for_sleep(db, deadline, future)
                turns.cancel(*key)
                future.result(timeout=2)
            assert signal.interrupts == signal.releases == 1 and monotonic() < deadline
            bulk.check_bulk_stop(api, user, session, writer)

        signal, completed = ObservedCancellation(), []

        def stop_after_first(index, done):
            if done:
                completed.append(index)
                db.cancel()

        with cancelled(), session(Op.MODEL_READ, product="schemoo", cancel=signal) as db, report_progress(stop_after_first):
            db.execute((generated, generated))
            raise AssertionError("Stopped batch returned rows")
        assert completed == [0] and signal.cancelled and signal.interrupts == signal.releases == 1

    def fill(remaining):
        def hold(index, done):
            if done and remaining > 1:
                fill(remaining - 1)
        with session() as db, report_progress(hold):
            assert db.execute((SELECT,))[0].rows == ROWS
            filled.append(remaining)

    with case("reuse"):
        filled = []
        fill(slots)
        assert filled == list(range(1, slots + 1))

    with case("restricted-transaction", Op.RAW_SESSION), session(Op.RAW_SESSION) as db:
        with closing(db.open_transaction()) as tx, raises(ConsoleQueryError) as error:
            tx.execute((Statement("DELETE FROM notes"),), session=db)
        assert error.exception.sqlstate == "42501"
    with case("design-import"), session(Op.INSPECT_CATALOG, writer) as db:
        live = db.inspect_catalog()
        source = dialect.import_design(live).document
        dialect.validate_design(source)
    with case("design-edit"):
        desired = dialect.edit_design(source, edit(source))
        assert "memo" in dialect.export_design(desired, "sql")
        assert "memo" not in dialect.export_design(source, "json")
    if reviewed:
        reviewed(api, ORIGIN, writer["writableId"], case, partial(session, Op.UPDATE_ROW, writer), refusal)
    else:
        with case("edit", Op.UPDATE_ROW, writes), session(Op.UPDATE_ROW, writer):
            raise AssertionError("Unexpected row edit support")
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
    with case("stale-delivery"):
        console = state.services.console
        reserve = partial(console.reserve_read_target, actor, connection_id=reader["id"], database=schema.database,
                          namespace=namespace, console_id="con_" + "1" * 32, statements=[SELECT], row_page_size=1)
        execution = reserve().id
        console.run(actor, execution)
        result, = console.get(actor, None, execution).results
        page = f"/common/query-executions/{execution}/results/{result.id}"
        first = api(user, "GET", page)
        assert first["rows"] == [list(ROWS[0])] and first["nextCursor"]
        queued = reserve(explain_analyze=False).id
        with raises(ConnectionNotFoundError), session() as db:
            with closing(db.open_read((SELECT,), page_memory_bytes=4096)) as read:
                assert read.page(0, 0, 1, session=db) == ROWS[:1]
                set_access(access(writer))
                with raises(ConnectionNotFoundError):
                    read.page(0, 1, 1, session=db)
    with case("reduction"):
        api(user, "POST", probe, status=404)
        discover(writer)
        with refusal(ApiProblem, "connection_not_found"):
            tool()
        assert api(user, "GET", diagrams + "?savedOnly=true")["workspaces"] == revoked
        if reader_mode != "server":
            api(user, "GET", path, status=404)
    with case("restoration"):
        set_access(full)
        denied = api(user, "GET", page, status=403, params={"cursor": first["nextCursor"]})
        assert denied["error"]["code"] == "console_connection_revoked"
        console.run(actor, queued)
        failed = console.get_owned(actor, queued)
        assert failed.status == "failed" and failed.error_code == "console_connection_revoked"
        analytics.check_late_grant(actor, user, reserve, set_access, access(writer), full)
        with session() as db:
            assert db.execute((SELECT,))[0].rows == ROWS
        assert api(user, "POST", probe)["ok"]
        assert discover(reader, writer)[reader["id"]] == choice
        if reader_mode != "server":
            assert api(user, "GET", path) == moved
    with case("logout"):
        api(user, "POST", "/auth/logout")
        assert state.auth.authorize_session(token) is None
        api(user, "POST", probe, status=401)


if __name__ == "__main__":
    recovery = sys.argv[1:] == ["--recovery"]
    report = dict(suite="working-recovery" if recovery else "adapters", status="failed", timings_ms={})
    try:
        if not __debug__ or (sys.argv[1:] and not recovery):
            raise RuntimeError("Assertions and a supported suite are required")
        os.environ.update(SCHEMII_STORAGE_MODE="memory", SCHEMII_DEPLOYMENT_MODE="authenticated",
                          SCHEMII_AUTH_ENABLED="1", SCHEMII_TRUSTED_ORIGINS=ORIGIN,
                          SCHEMII_SETUP_TOKEN=token_urlsafe(), SCHEMII_TARGET_EGRESS_MODE="internal-only",
                          SCHEMII_ALLOWED_TARGET_HOSTS="127.0.0.1,demo-postgres")
        if recovery:
            working_claims.check_recovery(api, ORIGIN, report["timings_ms"])
        else:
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
        report.update(working_claims.failure(error, __file__, bulk.__file__, analytics.__file__))
    print(json.dumps(report))
    raise SystemExit(report["status"] != "passed")
