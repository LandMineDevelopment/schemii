"""Follow one authorized schema through a saved model, a read tool and a shared dashboard."""

import csv
import json
from contextlib import ExitStack, closing, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from secrets import token_hex, token_urlsafe
from urllib.parse import quote
from unittest import TestCase
from threading import Lock
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from sqlglot import exp

import adapter_fixtures as inputs

from schemii.common.auth.service import COOKIE
from schemii.common.backends import TargetOperation as Op
from schemii.common.query_executions.cancellation import WorkerSession
from schemii.common.query_executions.errors import ConsoleServiceError
from working_reviews import DIAGRAMS, check_dialect

KEYS = {"links": ("book", "src", "dst"), "notes": ("id",), "pages": ("book", "page")}
COLUMNS = {(name, col) for name, key in KEYS.items() for col in key} | {("notes", "title")}
DETAIL = [[7, 1, 2]]
CHART_ID = "orders.by-day é%"


def check_late_grant(actor, user, reserve, set_access, reduced, full):
    """Restoring access cannot release a page fetched under an earlier grant."""
    console = user.app.state.services.console
    login = WorkerSession(user.app.state.auth, actor, user.cookies[COOKIE])
    execution = reserve(check_session=login).id
    console.run(actor, execution, check_session=login)
    result, = console.get(actor, None, execution, check_session=login).results
    restored = False

    def check_session():
        nonlocal restored
        if not restored and console.activity(actor, execution)["fetchedRows"]:
            set_access(reduced)
            set_access(full)
            restored = True
        login()

    with TestCase().assertRaises(ConsoleServiceError) as denial:
        console.page(actor, None, execution, result.id, None, check_session=check_session)
    assert restored and denial.exception.status == 403 and denial.exception.code == "console_connection_revoked"


def check_retained(open_session, statement, signal, rows, counted_pages, op):
    publish = Mock(return_value=True)
    with open_session(cancel=signal) as db:
        read = db.open_read((statement,), page_memory_bytes=4096, on_started=publish)
    with closing(read), open_session() as db:
        signal.cancel()  # The dispatch operation no longer owns this lease.
        publish.assert_called_once_with(read)
        assert signal.releases == 1 and not signal.interrupts
        result, = read.results
        export = op == Op.REPORT_EXPORT
        assert not result.rows and result.row_count == (len(rows) if counted_pages and not export else None)
        assert read.page(0, 0, 2, session=db) == rows[:2]
        # Fresh report downloads have one forward-only cursor. Console exports are independent.
        if not export:
            assert read.export_page(0, 0, 1, session=db) == rows[:1]
        assert read.page(0, 2, 2, session=db) == rows[2:]
        if not export:
            assert read.export_page(0, 1, 2, session=db) == rows[1:]


def check_readable(readable, namespace, profile):
    assert readable.schema.identity.profile_id == profile
    assert readable.allowed_columns == COLUMNS
    tables = {t.name: t for t in readable.schema.tables}
    for name, key in KEYS.items():
        assert tables[name].primary_key.columns == key
        assert all(c.nullable is False for c in tables[name].columns if c.name in key)
    edges = readable.schema.relationships
    assert sorted(e.source_columns for e in edges) == [("book", "dst"), ("book", "src")]
    for edge in edges:
        assert edge.source_namespace == edge.target_namespace == namespace
        assert (edge.source_table, edge.target_table, edge.target_columns) == ("links", "pages", KEYS["pages"])
    visible = readable.visible()
    assert visible.fingerprint == readable.schema.fingerprint and not visible.warnings
    assert not (visible.evidence or visible.relationships or visible.dependencies or visible.identity)
    assert sorted(t.name for t in visible.objects) == sorted(KEYS)
    assert {(t.name, c.name) for t in visible.objects for c in t.columns} == COLUMNS
    for table in visible.objects:
        assert table.namespace == namespace and not (table.primary_key or table.indexes or table.definition)
        assert all(c.default_expression is None and c.collation_name is None for c in table.columns)
    return visible


def check_calendar(case, session, dialect, fingerprint, cast_instants):
    # Local midnight in New York moves from 05:00 to 04:00 UTC at the spring transition.
    def local_day(index):
        instant = exp.Placeholder(this=index)
        if cast_instants:
            instant = exp.cast(instant, "timestamp with time zone")
        return dialect.bucket_time(instant, "day", "America/New_York", "timestamp with time zone")

    with case("calendar-boundaries"):
        first = exp.cast(exp.Placeholder(this="1"), "date")
        leap = exp.cast(exp.Placeholder(this="2"), "date")
        with TestCase().assertRaises(ValueError):
            dialect.bucket_time(first, "day", "Invalid/Zone", "date")
        prior = dialect.previous_period(leap, "day", prior_year=True, week_start="monday")
        query = exp.select(
            dialect.bucket_time(first, "week", "UTC", "date", week_start="monday"),
            dialect.bucket_time(first, "week", "UTC", "date", week_start="sunday"),
            dialect.bucket_time(prior, "day", "UTC", "date"),
            local_day("3"), local_day("4"),
        )
        inputs = ("2024-01-01", "2024-02-29", "2024-03-10T04:30:00Z", "2024-03-11T04:30:00Z")
        statement = dialect.compile(query, inputs, catalog_fingerprint=fingerprint)
        with session(Op.MODEL_READ, product="schemoo") as db:
            result, = db.execute((statement,))
        row, = result.rows
        assert tuple(map(str, row)) == ("2024-01-01", "2023-12-31", "2023-02-28", "2024-03-09", "2024-03-11")


def model_request(catalog):
    assert len(catalog["relationships"]) == 2
    assert {t["name"]: tuple(t["primaryKey"]) for t in catalog["tables"]} == KEYS
    nodes, edges = [dict(id="link", table="links", label="Link")], []
    fields = [dict(table="link", column="book")]
    for side in ("src", "dst"):
        pairs = [dict(sourceColumn="book", targetColumn="book"), dict(sourceColumn=side, targetColumn="page")]
        relation, = (r for r in catalog["relationships"] if r["pairs"] == pairs)
        assert relation["sourceNamespace"] == relation["targetNamespace"] == catalog["namespace"]
        assert (relation["sourceTable"], relation["targetTable"]) == ("links", "pages")
        assert not {"sourceColumn", "targetColumn"}.intersection(relation)
        nodes.append(dict(id=side, table="pages", label=side))
        edges.append(dict(id="to-" + side, source="link", target=side, relationshipId=relation["id"]))
        fields.append(dict(table=side, column="page"))
    assert edges[0]["relationshipId"] != edges[1]["relationshipId"]
    binding = {key: catalog[key] for key in ("connectionId", "database", "namespace", "sourceToken")}
    return dict(**binding, name="Linked pages", catalogFingerprint=catalog["fingerprint"],
                definition=dict(root="link", nodes=nodes, edges=edges), explore=dict(fields=fields))


def diagram(api, user, reader, fixture, choice):
    namespace = fixture.namespace
    assert choice["mode"] == "read_only" and choice["namespace"] == namespace
    assert choice["generation"] == str(reader["generation"])
    request = dict(connectionId=reader["id"], expectedConnectionRevision=reader["revision"],
                   generation=choice["generation"])
    opened = api(user, "POST", DIAGRAMS, request)
    saved = opened["workspace"]
    assert saved["connectionId"] == reader["id"] and saved["connectionRevision"] == reader["revision"]
    assert saved["namespace"] == namespace and saved["database"] == choice["database"]
    assert saved["mode"] == "read_only" and saved["generation"] == choice["generation"]
    assert saved["fingerprint"] == opened["catalog"]["fingerprint"]
    path = DIAGRAMS + "/" + saved["id"]
    layout = dict(expectedRevision=1, tables=[dict(name="notes", x=42, y=-8)])
    moved = api(user, "PUT", path + "/layout", layout)
    assert moved["catalog"] == opened["catalog"]
    assert moved["tables"] == layout["tables"] and moved["workspace"]["revision"] == 2
    assert api(user, "POST", DIAGRAMS, request) == moved
    assert moved["canDesign"] is (fixture.edit is not None)
    return path, moved


def check_model(api, user, fixture, reader, sources, step=nullcontext):
    with step("model-catalog"):
        assert all(item["available"] and "model_read" in item["actions"] for item in sources.values())
        catalogs = {key: api(user, "GET", "/schemoo/catalog", params=dict(connection_id=key, namespace=fixture.namespace))
                    for key in sources}
        assert all(c["connectionId"] == key and c["namespace"] == fixture.namespace for key, c in catalogs.items())
        catalog = catalogs[reader]
        assert catalog["supportsListAggregate"] is fixture.list_aggregate
        if fixture.seed:
            # This layout was saved through the snapshot API before the model was opened.
            assert catalog["positions"] == [dict(name="notes", x=42, y=-8)]
        columns = {(t["name"], c["name"]): c for t in catalog["tables"] for c in t["columns"]}
        assert columns.keys() == COLUMNS
        for (_, name), column in columns.items():
            assert column["comparisonGroup"] and column["family"] == ("text" if name == "title" else "integer")
    with step("model-save"):
        request = model_request(catalog)
        path = "/schemoo/models/" + api(user, "POST", "/schemoo/models", request, 201)["id"]
        model = api(user, "GET", path)
        query = dict(expectedRevision=model["revision"], explore=model["explore"])

    with step("model-drift"):
        # Change only the second component of one baseline. The saved model must remain usable.
        draft = deepcopy(model["definition"])
        assert [(n["id"], n["table"]) for n in draft["nodes"]] == [("link", "links"), ("src", "pages"), ("dst", "pages")]
        assert draft["sourceContract"]["relationships"] == catalog["relationships"]
        source_id = request["definition"]["edges"][0]["relationshipId"]
        source, = (r for r in draft["sourceContract"]["relationships"] if r["id"] == source_id)
        source["pairs"][1]["sourceColumn"] = "dst"
        error = api(user, "POST", path + "/validate", dict(**query, definition=draft), 422)["error"]
        assert error["code"] == "model_source_drift"
        assert ("changed_relationship", source_id) in {(i["kind"], i.get("relationshipId")) for i in error["details"]["issues"]}

    with step("model-rows"):
        check_rows(api, user, path, query, DETAIL, reader if Op.AI_READ in fixture.reads else None)
    with step("model-number-scope"):
        check_number_scope(api, user, catalog)
    return model, catalog


def check_rows(api, user, path, query, expected, assistant_source=None):
    run = api(user, "POST", path + "/executions", dict(**query, consoleId="con_" + token_hex(16)), 201)
    execution = "/common/query-executions/" + run["execution"]["id"]
    receipt = api(user, "GET", execution)
    assert receipt["status"] == "succeeded", receipt["errorCode"]
    result, = receipt["results"]
    page = execution + "/results/" + result["id"]
    try:
        data = api(user, "GET", page)
        assert data["rows"] == expected and not data["truncated"] and data["nextCursor"] is None
        if assistant_source:
            from schemii.common.ai.targets import check_target
            services = user.app.state.services
            actor = api(user, "GET", "/auth/me")["user"]["id"]
            binding = check_target(services.connections.for_product("schemoo"), actor, assistant_source)
            execution_id = run["execution"]["id"]
            sources = services.console.schemoo_sources
            assert Op.MODEL_READ in sources(actor, execution_id, binding)[1]
            changed = replace(binding, grant_revision=binding.grant_revision + 1)
            with TestCase().assertRaises(ConsoleServiceError) as refused:
                sources(actor, execution_id, changed)
            assert refused.exception.code == "console_execution_not_found"
    finally:
        api(user, "DELETE", page, status=204)
    return run["plan"]


def check_number_scope(api, user, catalog):
    request = dict(model_request(catalog), name="Required book number")
    definition = request["definition"]
    # Both pages match book 7. The link's summary should still total 7 on each page.
    definition["edges"][0] = dict(id="book", kind="logical", source="link", target="src",
                                  sourceColumn="book", targetColumn="book")
    total = dict(id="total", label="Total", operation="sum", column="book")
    summary = dict(kind="aggregate", source="link", groupBy=KEYS["links"], outputs=[total])
    definition["nodes"].append(dict(id="summary", table="links", label="Summary", derivation=summary))
    request["explore"]["fields"] = [dict(table="src", column="book"), dict(table="summary", column="total")]
    alternative = dict(id="by-book", inputs=[dict(id="book", type="number", label="Book")],
                       conditions=[dict(table=t, column="book", parameterId="book") for t in ("link", "src")])
    definition["scopes"] = [dict(id="books", kind="required", rowBehavior="keep_unmatched", alternatives=[alternative])]
    definition["measures"] = [dict(id="pages", label="Page total", visibility="visible", aggregate="sum",
        input=dict(table="src", column="book", family="integer"), factKey=KEYS["pages"], additivity="additive")]
    model = api(user, "POST", "/schemoo/models", request, 201)
    path = "/schemoo/models/" + model["id"]

    def query(value, root="link", **outputs):
        explore = dict(outputs or model["explore"], root=root, selections=dict(books=dict(values=dict(book=value))))
        return dict(expectedRevision=model["revision"], explore=explore)

    named = query("7", "src", measure=dict(id="pages", modelRevision=model["revision"]))
    assert check_rows(api, user, path, named, [[14]])["measure"]["id"] == "pages"
    large = 9007199254740993
    for root in ("link", "src"):
        check_rows(api, user, path, query("7", root), [[7, 7], [7, 7]])
    plan = check_rows(api, user, path, query(str(large)), [])
    assert plan["activeScopes"] == ["books"] and str(large) in plan["sql"]
    assert plan["parameterValues"]["books"]["book"] == large
    for value, expected in ((large, large), (f"{large}.0", large), ("9.007199254740993e15", large), ("0.1", 0.1)):
        plan = api(user, "POST", path + "/plan", query(value))
        assert plan["parameterValues"]["books"]["book"] == expected

    # The only row has book 7. Rounding the first input would expose that row.
    for value in ("7.0000000000000001", "1e-999999", "1e999999", "NaN", "1__2", True):
        assert api(user, "POST", path + "/plan", query(value), 422)["error"]["code"] == "invalid_model_query"


def tool_catalog(services, actor, namespace, reader):
    from schemii.schemoo.ai_tools import execute_action

    action = dict(operation="catalog", args=dict(connectionId=reader, namespace=namespace))
    return execute_action(services, actor, None, action)


def check_tool(catalog, result):
    assert result["relationships"] == catalog["relationships"]
    assert not {"workspaceId", "positions"}.intersection(result)
    columns = [(t["name"], c) for t in result["tables"] for c in t["columns"]]
    assert {(table, c["name"]) for table, c in columns} == COLUMNS
    assert all(set(c) == {"name", "ordinal", "dataType", "nullable"} for _, c in columns)


def dashboard_request(model):
    fields = model["explore"]["fields"]
    book, src, dst = fields
    tiles = [
        dict(id="detail", kind="detail", title="Links", detailFields=fields),
        dict(id=CHART_ID, kind="bar", title="Sources", dimensions=[book], detailFields=fields,
             measures=[dict(src, aggregate="count_distinct")]),
        dict(id="group", kind="aggregate", title="Links by book", dimensions=[book],
             measures=[dict(src, aggregate="count"), dict(dst, aggregate="count_distinct")]),
        dict(id="total", kind="kpi", title="Destinations", measures=[dict(dst, aggregate="count")]),
    ]
    return dict(name="Pages", modelId=model["id"], modelRevision=model["revision"], tiles=tiles)


def check_stream(viewer, path, request, expected):
    url = "/api/v1" + path + "/executions/stream"
    controls = "/api/v1/common/query-controls"
    def reserve():
        return viewer.post(controls, json={"path": url, "method": "POST"}).json()["id"]
    early = reserve()
    assert viewer.delete(f"{controls}/{early}").json() == {"state": "confirmed"}
    assert viewer.post(url, json=request, headers={"Query-Control": early}).status_code == 409
    key = reserve()
    response = viewer.post(url, json=request, headers={"Query-Control": key})
    assert response.status_code == 200
    start, execution, *events, end = map(json.loads, response.iter_lines())
    assert start["type"] == "start" and not start["tileErrors"]
    assert execution["type"] == "execution" and execution["executionId"] and end == {"type": "end"}
    assert viewer.get(f"{controls}/{key}").json() == viewer.delete(f"{controls}/{key}").json() == {"state": "completed"}
    assert viewer.get("/api/v1/common/query-executions/" + execution["executionId"]).status_code == 403
    assert [t["tileId"] for t in start["tiles"]] == list(expected)
    assert all("sql" not in t["plan"] for t in start["tiles"])
    assert len(events) == 2 * len(expected)
    for i, (tile, rows) in enumerate(expected.items()):
        page, done = events[2 * i:2 * i + 2]
        assert page["tileId"] == done["tileId"] == tile
        assert page["type"] == "rows" and page["rows"] == rows
        assert done["type"] == "complete" and done["rowCount"] == len(rows) and not done["limitReached"]
        assert done["snapshotAt"] == start["snapshotAt"]


def check_reports(case, api, admin, author, viewer, model, reader, fixture, alias=None):
    # Only the managed restart supplies an alias. Keep the paired case inventory unchanged.
    step = case if alias else nullcontext
    with case("shared-dashboard"):
        root = "/schemer/dashboards"
        dashboard = api(author, "POST", root, dashboard_request(model), 201)
        path = root + "/" + dashboard["id"]
        chart, export = path + "/tiles/" + quote(CHART_ID, safe=""), path + "/tiles/detail/export"
        request = dict(expectedRevision=dashboard["revision"])
        drill = dict(request, selection=dict(measureIndex=0, dimensions=[dict(table="link", column="book", value=7)]))

        def access(*, can_drill=False, can_export=False):
            connection = dict(owner_id=reader["ownerId"], connection_id=reader["id"],
                              allow_authoring=False, allow_analytics=fixture.seed is not None)
            grant = dict(dashboard_id=dashboard["id"], owner_id=dashboard["ownerId"],
                         connection_id=reader["id"], connection_owner_id=reader["ownerId"],
                         can_drill=can_drill, can_export=can_export)
            return dict(direct_access=dict(capabilities=["schemer:access"], connections=[connection], dashboards=[grant]))

        login = dict(username="viewer-" + dashboard["id"], password=token_urlsafe())
        saved = api(admin, "POST", "/admin/accounts", dict(**login, display_name="Viewer", **access()), 201)
        account = "/admin/accounts/" + saved["id"]
        if alias:
            with step("alias-reject"):
                invalid = access(can_export=True)
                for key in ("connections", "dashboards"):
                    invalid["direct_access"][key][0]["connection_id"] = alias["id"]
                api(admin, "PATCH", account, invalid, 422)
        with step("dashboard-read"):
            assert api(viewer, "POST", "/auth/login", login)["capabilities"] == ["schemer:access"]
            api(viewer, "GET", "/connections/discovery?product=schemer", status=403)
            query = dict(modelId=model["id"], expectedRevision=model["revision"], explore=model["explore"])
            api(viewer, "POST", "/schemer/query", query, 403)
            api(viewer, "POST", root, dashboard_request(model), 403)
            context = api(viewer, "GET", path + "/context")
            assert not context["catalog"] and context["model"]["definition"] == {"scopes": []}
            assert context["permissions"] == dict(edit=False, drill=False, export=False)
            check_stream(viewer, path, request, {"detail": DETAIL, CHART_ID: [[7, 1]], "group": [[7, 1, 1]], "total": [[1]]})

    def forbidden(url, payload):
        assert api(viewer, "POST", url, payload, 403)["error"]["code"] == "report_action_forbidden"

    with case("shared-drill"):
        forbidden(chart + "/executions/stream", drill)
        forbidden(export, request)
        api(admin, "PATCH", account, access(can_drill=True))
        other = dict(request, selection=dict(measureIndex=0, dimensions=[dict(table="notes", column="id", value=1)]))
        error = api(viewer, "POST", chart + "/executions/stream", other, 422)["error"]
        assert error["code"] == "invalid_tile_drill"
        check_stream(viewer, chart, drill, {CHART_ID: DETAIL})
        forbidden(export, request)

    def download():
        if Op.REPORT_EXPORT not in fixture.reads:
            assert api(viewer, "POST", export, request, 403)["error"]["code"] == "target_operation_unsupported"
            return
        response = viewer.post("/api/v1" + export, json=request)
        assert response.status_code == 200 and response.headers["x-schemer-snapshot"] == "fresh"
        assert response.headers["content-type"].startswith("text/csv")
        assert list(csv.reader(response.iter_lines())) == [["Link.book", "src.page", "dst.page"], ["7", "1", "2"]]

    with case("shared-export"):
        api(admin, "PATCH", account, access(can_export=True))
        forbidden(chart + "/executions/stream", drill)
        download()

    with case("shared-revoke"):
        api(admin, "PATCH", account, access())
        forbidden(export, request)
        api(admin, "PATCH", account, dict(direct_access=dict(capabilities=["schemer:access"])))
        api(viewer, "POST", path + "/executions/stream", request, 404)
        assert not api(viewer, "GET", root)["dashboards"]
        api(admin, "PATCH", account, access(can_export=True))
        download()
        if alias and Op.AI_READ in fixture.reads:
            check_assistant_chats(step, api, admin, author, viewer, model, dashboard, reader)
        with step("viewer-logout"):
            api(viewer, "POST", "/auth/logout")


# Only the scripted provider substitution is process-global.
_scripted_provider = Lock()


def check_assistant_chats(case, api, admin, author, viewer, model, dashboard, reader):
    """Exercise the saved subjects after restart without contacting a provider."""
    from schemii.common.ai.pi import PiReply

    selection = dict(providerId="openai", aiModelId="fixture")
    with case("assistant-denied"):
        denied = api(viewer, "POST", "/schemer/ai/chats", dict(selection, dashboardId=dashboard["id"]), 404)
        assert denied["error"]["code"] == "connection_not_found"
    chats = []
    with _scripted_provider, ExitStack() as stack:
        for product, subject, key, modes, read, write in (
            ("schemoo", model, "modelId", dict(get_model="ask", list_connections="disabled", list_models="disabled"),
             "get_model", "update_model"),
            ("schemer", dashboard, "dashboardId", dict(get_dashboard="ask", list_dashboards="disabled"),
             "get_dashboard", "update_dashboard"),
        ):
            with case("assistant-" + product):
                service = getattr(author.app.state, product + "_ai")
                runtime = stack.enter_context(patch.object(service, "runtime"))
                runtime.run.return_value = PiReply("Ready", ())
                path = f"/{product}/ai/chats"
                body = {**selection, key: subject["id"], "modes": modes}
                chat = api(author, "POST", path, body, 201)
                path += "/" + chat["id"]
                api(author, "POST", path + "/messages", dict(expectedRevision=chat["revision"], text="Help"), 202)
                current = api(author, "GET", path)
                assert current["status"] == "idle" and current["messages"][-1]["text"] == "Ready"
                args, options = runtime.run.call_args
                system, tools = args[4], args[6]
                check_dialect(reader, json.loads(system.split("\nDIALECT ")[1].splitlines()[0]))
                messages = json.dumps(options["messages"], ensure_ascii=False)
                assert subject["id"] in messages and reader["id"] not in messages
                assert not any(field in messages for field in ("sourceContract", "tileSummaries", "Café"))
                assert read in str(tools) and write not in str(tools)
                chats.append((path, current["revision"], runtime))

        with case("assistant-revoke"):
            # Retain product, authoring and analytics access. Only AI access changes.
            reduced = inputs.access(reader, managed=True)
            reduced["direct_access"]["connections"][0]["allow_ai"] = False
            api(admin, "PATCH", "/admin/accounts/" + dashboard["ownerId"], reduced)
            assert api(author, "GET", "/connections/" + reader["id"]) == reader
            for path, revision, runtime in chats:
                blocked = api(author, "POST", path + "/messages", dict(expectedRevision=revision, text="Retry"), 404)
                assert blocked["error"]["code"] == "connection_not_found"
                runtime.run.assert_called_once()


@contextmanager
def managed_clients(app, options):
    with closing(TestClient(app, **options)) as user, closing(TestClient(app, **options)) as viewer:
        yield user, viewer


def reopen_file(api, admin, origin, fixture, registration, progress):
    """Read both registrations from PostgreSQL in the restarted process. Grant only one."""
    options = dict(base_url=origin, headers={"Origin": origin}, follow_redirects=False)
    reader, alias, login, actor = registration
    key = reader["id"]
    step = progress.step
    with progress.resource("clients", managed_clients(admin.app, options)) as (user, viewer):
        with step("reader-login"):
            api(user, "POST", "/auth/login", login)
            me = api(user, "GET", "/auth/me")
            assert me["user"]["id"] == actor and not me["is_admin"]
            assert api(user, "GET", "/connections/" + key) == reader
            api(user, "GET", "/connections/" + alias["id"], status=404)
            api(admin, "GET", "/admin/schemii-connections/" + key, status=404)
        with step("discovery"):
            picker = "/connections/discovery?product="
            choice, = api(user, "GET", picker + "schemii")["connections"]
            assert choice["profile"] == reader and choice["available"] and "inspect_catalog" in choice["actions"]
        with step("diagram"):
            path, saved = diagram(api, user, reader, fixture, choice)
            assert api(user, "GET", path) == saved
        with step("model-discovery"):
            source, = api(user, "GET", picker + "schemoo")["connections"]
            assert source["profile"] == reader
        model, _ = check_model(api, user, fixture, key, {key: source}, step)
        check_reports(step, api, admin, user, viewer, model, reader, fixture, alias)
        with step("alias-grant"):
            # A grant on the alias cannot keep the original profile visible or release its saved layout.
            api(admin, "PATCH", "/admin/accounts/" + actor, inputs.access(alias, managed=True))
            other, = api(user, "GET", picker + "schemii")["connections"]
            assert other["profile"] == alias and other["database"] == choice["database"]
            api(user, "GET", "/connections/" + key, status=404)
            api(user, "GET", path, status=404)
        with step("reader-logout"):
            api(user, "POST", "/auth/logout")
