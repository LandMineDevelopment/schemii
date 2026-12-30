"""Consumer reads through HTTP, the shared Console and an in-memory row fixture."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem, install_api_error_handlers
from schemii.common.auth.middleware import AuthenticationMiddleware
from schemii.common.backends import TargetOperation
from schemii.common.backends.console import ConsoleResultColumn
from schemii.common.backends.placement import SessionTrait
from schemii.common.backends.results import QueryResult
from schemii.common.connections.handoff import Action, Intent
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.query_executions import control_http, routes as results
from schemii.product_placement import resolve
from schemii.schemii.console.repository import InMemoryConsoleRepository
from schemii.schemii.console.service import ConsoleService
from schemii.schemii.workspaces.store import InMemoryWorkspaceRepository
from schemii.schemoo import ai_tools, models, routes
from testing import test_model_measures as fixture
from testing import test_model_summary as summary
from testing.test_calculated_measures import LINE, ORDER, calculation, explore

PIN = {"id": "sold", "modelRevision": 1}
QUERY = {"measure": PIN}
CONTROLS = "/api/v1/common/query-controls"


class SemanticAPI(fixture.ModelFixture):
    actor: str | None

    def setUp(self):
        super().setUp()
        self.connect("duckdb")
        self.actor = "author"
        self.rights_now = ["schemoo:access"]
        self.access.get.return_value.id = self.connection
        self.access.get.return_value.backend = "duckdb"
        self.access.resource_id = self.access.check_sources = None
        self.session.open_read = self.open_read
        self.truncated = False
        self.statements = []
        self.measure.pop("timeField")
        self.measure.update(factKey=["id"], dimensions=[ORDER, LINE])
        self.rules["exposedFields"].extend([ORDER, LINE])
        self.rules["measures"].extend(
            [
                dict(self.measure, id="visits", dimensions=[ORDER], aggregate="count"),
                dict(
                    self.measure,
                    id="private",
                    label="Secret measure",
                    visibility="hidden",
                ),
            ]
        )
        self.rules["calculations"] = [
            calculation("rate", "sold", "visits"),
            calculation("share", "sold"),
            dict(calculation("internal", "sold"), visibility="hidden"),
        ]
        tag = fixture.field("tag", "id")
        start = dict(id="start", type="integer", defaultValue=1234567, label="Hidden input")
        self.scope.update(
            label="Hidden filter label",
            alternatives=[
                dict(id="first", conditions=[dict(tag, operator="lte", value=4)]),
                dict(
                    id="since",
                    inputs=[start],
                    conditions=[dict(tag, operator="gte", parameterId="start")],
                ),
            ],
        )
        self.model = self.create()
        self.session.inspect_readable.reset_mock()
        self.base = f"/api/v1/schemoo/models/{self.model.id}"
        self.discover = self.base + "/measures"
        self.manifest = self.discover + "/manifest?expected_revision=1"
        self.execute = self.base + "/executions"

        self.services.console = ConsoleService(
            repository=InMemoryConsoleRepository(),
            connection_access=self.access,
            workspaces=InMemoryWorkspaceRepository(),
            backends=Mock(),
            row_page_size=1,
        )
        self.addCleanup(self.services.console.close)
        app = FastAPI()
        app.state.services = self.services
        app.state.auth = SimpleNamespace(
            enabled=True,
            resolve=lambda _: {"id": self.actor} if self.actor else None,
            capabilities=lambda _: self.rights_now,
        )
        app.add_middleware(control_http.QueryControlMiddleware)
        app.add_middleware(AuthenticationMiddleware, run_native=asyncio.to_thread)
        install_api_error_handlers(app)
        app.include_router(routes.router)
        app.include_router(results.router, prefix="/api/v1/common")
        app.include_router(control_http.router, prefix="/api/v1/common")
        self.client = TestClient(
            app, base_url="https://localhost", headers={"Origin": "https://localhost"}
        )
        self.addCleanup(self.client.close)

    def open_read(self, statements, *, on_started, explain_analyze, **kwargs):
        """Run the actual compiled statement and retain the provider's result for HTTP paging."""
        if not self.statements:
            rows = summary.ModelSummaryTest()
            self.addCleanup(rows.doCleanups)
            rows.setUp()
            self.db = rows.db
        self.assertIsNone(explain_analyze)
        (statement,) = statements
        self.assertEqual(statement.purpose, "analytics")
        self.statements.append(statement)
        lease = self.lease = Mock()
        self.assertTrue(on_started(lease))
        result = self.db.execute(statement.sql, statement.parameters)
        columns = tuple(
            ConsoleResultColumn(name=c[0], data_type=str(c[1])) for c in result.description
        )
        data = tuple(result.fetchall())
        lease.results = (
            QueryResult(0, "SELECT", columns, (), self.truncated, row_count=len(data)),
        )
        lease.page.side_effect = lambda index, offset, size, **kwargs: data[offset : offset + size]
        return lease

    def start(self, body):
        response = self.client.post(self.execute, json=body)
        self.assertEqual(response.status_code, 201, response.text)
        result = response.json()
        url = result["executionUrl"]
        receipt = self.client.get(url).json()
        self.assertEqual(receipt["status"], "succeeded", receipt)
        return result, url + "/results/" + receipt["results"][0]["id"]

    @patch.object(PostgresConnectionRepository, "profile_from_row")
    def test_model_placement_preserves_the_revision_and_execution_route(self, profile):
        profile.return_value = self.access.get.return_value
        model = dict(id=self.model.id, revision=1, connection_id=self.connection, source="author")
        cursor, session = Mock(), Mock()

        def select(purpose, item=None):
            cursor.fetchone.side_effect = [model, {"id": self.connection}]
            intent = Intent(purpose, self.model.id, item)
            action = resolve(self.access, cursor, "author", session, intent)
            assert isinstance(action, Action)
            self.assertIs(action.plan, self.access.plan_operation.return_value)
            self.assertEqual(action.revisions, (self.model.id, 1))
            call = self.access.plan_operation.call_args
            self.assertEqual(call.args, ("author", self.connection, TargetOperation.MODEL_READ))
            self.assertIs(call.kwargs["locked"].profile, profile.return_value)
            self.assertIs(call.kwargs["write_session"], session)
            return action

        for purpose, item, path in (
            ("model.measures", None, self.discover),
            ("model.measures", "1", self.discover),
            ("model.manifest", "1", self.discover + "/manifest"),
        ):
            action = select(purpose, item)
            self.assertEqual((action.method, action.path), ("GET", path))
            self.assertEqual(action.query, b"expected_revision=1")
            self.assertFalse(self.access.plan_operation.call_args.kwargs["traits"])
            self.assertEqual(self.client.get(path + "?" + action.query.decode()).status_code, 200)
        action = select("model.executions")
        self.assertEqual((action.method, action.path, action.query), ("POST", self.execute, b""))
        self.assertEqual(
            self.access.plan_operation.call_args.kwargs["traits"],
            {SessionTrait.RETAINED},
        )
        for purpose in ("model.measures", "model.manifest"):
            for item, status in (("2", 409), ("0", 422), ("1&other=2", 422)):
                with self.assertRaises(ApiProblem) as denied:
                    select(purpose, item)
                self.assertEqual(denied.exception.status_code, status)
        with self.assertRaises(ApiProblem) as missing:
            select("model.manifest")
        self.assertEqual(missing.exception.status_code, 422)

    def test_one_readable_projection_and_deterministic_public_manifest(self):
        response = self.client.get(self.discover)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["modelId"], self.model.id)
        self.assertEqual(data["modelRevision"], 1)
        self.session.inspect_readable.assert_called_once()
        by_id = {m["id"]: m for m in data["measures"]}
        self.assertEqual(set(by_id), {"sold", "visits", "rate", "share"})
        self.assertEqual(
            by_id["sold"],
            {
                "id": "sold",
                "label": "Units sold",
                "aggregate": "sum",
                "additivity": "additive",
                "units": "pieces",
                "displayFormat": "number",
                "dimensions": [ORDER, LINE],
                "grain": {"table": "sale", "keyCount": 1},
                "requiredScopeIds": ["completed"],
            },
        )
        self.assertEqual(by_id["rate"]["dimensions"], [ORDER])
        self.assertEqual(by_id["rate"]["componentIds"], ["sold", "visits"])
        self.assertEqual(by_id["share"]["calculation"]["denominatorGrain"], "total")
        start = dict(id="start", type="integer", multiple=False, required=False)
        options = [dict(id="first", inputs=[]), dict(id="since", inputs=[start])]
        scope = dict(id="completed", kind="required", requirement="optional")
        self.assertEqual(
            data["scopes"], [dict(scope, rowBehavior="require_matching", alternatives=options)]
        )
        transfer = self.client.get(self.manifest)
        self.assertEqual(transfer.content, self.client.get(self.manifest).content)
        data.pop("modelId")
        self.assertEqual(
            transfer.json(),
            dict(data, version=1, requiresRebinding=True, requiresRevalidation=True),
        )
        self.assertNotIn(self.model.id, transfer.text)
        excluded = (
            "private internal Secret Hidden 1234567 quantity tag lines factKey conditions "
            "sourceContract sql connection database namespace author execution rows"
        )
        for private in [self.connection, *excluded.split()]:
            self.assertNotIn(private, response.text + transfer.text)
        self.assertEqual(self.statements, [])
        self.assertEqual(self.session.inspect_readable.call_count, 3)
        self.assertEqual(self.client.get(self.discover + "/manifest").status_code, 422)
        self.assertEqual(self.client.put(self.discover, json={}).status_code, 405)

    def test_same_compilation_and_rows_as_explore_including_filter_choices(self):
        choice = {"completed": {"alternativeId": "since", "values": {"start": "3"}}}
        for key, expected in (("sold", 17), ("rate", 17 / 3), ("share", 1.0)):
            with self.subTest(key=key):
                legacy, legacy_page = self.start(
                    {
                        "consoleId": "con_" + "a" * 32,
                        "expectedRevision": 1,
                        "explore": explore(key, selections=choice),
                    }
                )
                ref = dict(PIN, id=key)
                result, page = self.start(dict(measure=ref, selections=choice))
                self.assertEqual(self.statements[-1], self.statements[-2])
                self.assertEqual(
                    result["effectiveScopes"],
                    legacy["plan"]["measure"]["effectiveScopes"],
                )
                self.assertEqual(result["measure"], ref)
                self.assertEqual(result["completeness"], "single_aggregate")
                self.assertEqual(result["rowLimit"], 100)
                self.assertNotIn("plan", result)
                self.assertNotIn("start", str(result))
                for url in (legacy_page, page):
                    self.assertEqual(self.client.get(url).json()["rows"], [[expected]])
                    self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.session.inspect_readable.call_count, 6)

    def test_cursor_truncation_stop_and_single_use_controls(self):
        self.truncated = True
        body = dict(QUERY, dimensions=[ORDER], limit=2)
        receipt, page = self.start(body)
        self.assertEqual((receipt["completeness"], receipt["rowLimit"]), ("unknown_at_limit", 2))
        first = self.client.get(page).json()
        self.assertTrue(first["truncated"])
        self.assertTrue(first["nextCursor"])
        last = self.client.get(page, params={"cursor": first["nextCursor"]}).json()
        self.assertIsNone(last["nextCursor"])
        self.assertCountEqual(first["rows"] + last["rows"], [[1, 5], [2, 5]])
        self.assertEqual(self.client.delete(page).status_code, 204)
        pending, unread = self.start(QUERY)
        self.assertEqual(self.client.delete(pending["executionUrl"]).status_code, 200)
        self.assertEqual(self.client.get(unread).status_code, 410)
        stop = self.client.post(CONTROLS, json=dict(path=self.execute, method="POST")).json()["id"]
        self.assertEqual(self.client.delete(f"{CONTROLS}/{stop}").json(), {"state": "confirmed"})
        denied = self.client.post(self.execute, headers={"Query-Control": stop}, json=body)
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(len(self.statements), 2)

    def test_unavailable_and_invalid_selections_do_not_run(self):
        for fields in (
            {},
            {"measure": {"id": "sold"}},
            dict(QUERY, sql="SELECT 1"),
            dict(QUERY, definition=self.rules),
            dict(QUERY, limit=101),
            dict(QUERY, dimensions=[ORDER, ORDER]),
            dict(QUERY, dimensions=[dict(ORDER, aggregate="sum")]),
            dict(QUERY, dimensions=[fixture.field("sale", "tenant")]),
            {"measure": dict(PIN, id="rate"), "dimensions": [LINE]},
            {"measure": dict(PIN, modelRevision=True)},
            {"measure": dict(PIN, id="internal")},
            {"measure": dict(PIN, id="private")},
            dict(QUERY, selections={"ghost": {}}),
            dict(QUERY, selections={"completed": {"alternativeId": "expired"}}),
            dict(QUERY, selections={"completed": {"values": {"start": 3}}}),
            dict(QUERY, selections={"completed": {"active": False}}),
            dict(
                QUERY,
                selections={"completed": {"alternativeId": "since", "values": {"start": "x"}}},
            ),
        ):
            with self.subTest(fields=fields):
                reply = self.client.post(self.execute, json=fields)
                self.assertEqual(reply.status_code, 422, reply.text)
                self.assertNotIn("Hidden", reply.text)
        for action in ("execute_model", "update_model"):
            with self.assertRaises(ValidationError):
                fixture.action(action, modelId=self.model.id, **QUERY)
        self.assertNotIn("MeasureQuery", str(ai_tools.tool_definitions()))
        self.assertEqual(self.statements, [])

    def test_empty_catalog_and_missing_saved_key_evidence(self):
        self.rules["calculations"] = []
        for entry in self.rules["measures"]:
            entry["visibility"] = "hidden"
        hidden = self.save(self.model, self.rules)
        self.assertEqual(
            self.client.get(self.discover).json(),
            {
                "modelId": self.model.id,
                "modelRevision": 2,
                "measures": [],
                "scopes": [],
            },
        )
        # A legacy record has only today's live key, no saved grain proof.
        self.measure["visibility"] = "visible"
        self.repository.update(
            "author",
            hidden.id,
            models.ModelUpdate(
                expected_revision=2,
                name=hidden.name,
                definition=models.ModelDefinition.model_validate(self.rules),
            ),
        )
        for response in (
            self.client.get(self.discover),
            self.client.post(self.execute, json={"measure": dict(PIN, modelRevision=3)}),
        ):
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()["error"]["code"], "model_source_drift")
        self.assertEqual(self.statements, [])

    def test_required_input_and_inapplicable_conditional_filter(self):
        self.scope["alternatives"] = self.scope["alternatives"][1:]
        self.scope["alternatives"][0]["inputs"][0].pop("defaultValue")
        self.rules["scopes"].append(
            dict(
                id="region",
                kind="conditional",
                requirement="optional",
                **fixture.alternatives(dict(table="order", column="id", value=1)),
            )
        )
        self.save(self.model, self.rules)
        data = self.client.get(self.discover).json()
        self.assertTrue(data["scopes"][0]["alternatives"][0]["inputs"][0]["required"])
        query = {"measure": dict(PIN, modelRevision=2)}
        self.assertEqual(self.client.post(self.execute, json=query).status_code, 422)
        choices = {"completed": {"values": {"start": 3}}, "region": {}}
        unused = self.client.post(self.execute, json=dict(query, selections=choices))
        self.assertEqual(unused.json()["error"]["code"], "invalid_measure_scope")
        self.assertEqual(self.statements, [])
        choices.pop("region")
        _, page = self.start(dict(query, selections=choices))
        self.assertEqual(self.client.get(page).json()["rows"], [[17]])

    def test_conditional_input_requires_its_own_emitted_predicate(self):
        conditions = fixture.alternatives(
            dict(table="sale", column="quantity", operator="gte", value=0),
            dict(ORDER, parameterId="orderId"),
            inputs=[dict(id="orderId", type="integer")],
        )
        self.rules["scopes"].append(
            dict(
                id="region",
                kind="conditional",
                requirement="optional",
                rowBehavior="require_matching",
                **conditions,
            )
        )
        self.save(self.model, self.rules)
        query = dict(
            measure=dict(PIN, modelRevision=2),
            selections={"region": {"values": {"orderId": 2}}},
        )
        response = self.client.post(self.execute, json=query)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["error"]["code"], "invalid_measure_scope")
        self.assertEqual(self.statements, [])
        _, page = self.start(dict(query, dimensions=[ORDER]))
        self.assertEqual(self.client.get(page).json()["rows"], [[2, 5]])

    def test_actor_rights_and_current_readability(self):
        for actor, rights, status in (
            (None, [], 401),
            ("author", ["schemer:access"], 403),
            ("stranger", ["schemoo:access"], 404),
        ):
            self.actor, self.rights_now = actor, rights
            self.assertEqual(self.client.get(self.discover).status_code, status)
            self.assertEqual(self.client.get(self.manifest).status_code, status)
            self.assertEqual(self.client.post(self.execute, json=QUERY).status_code, status)
        self.session.inspect_readable.assert_not_called()
        self.actor = "author"
        for column in ("id", "quantity"):
            self.session.inspect_readable.return_value = fixture.readable("duckdb", denied=column)
            for response in (
                self.client.get(self.discover),
                self.client.get(self.manifest),
                self.client.post(self.execute, json=QUERY),
            ):
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()["error"]["code"], "model_source_drift")
                self.assertNotIn("quantity", response.text)
        self.assertEqual(self.statements, [])

    def test_session_loss_during_source_read_denies_discovery(self):
        def sign_out():
            self.actor = None
            return fixture.readable("duckdb")

        self.session.inspect_readable.side_effect = sign_out
        denied = self.client.get(self.discover)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["error"]["code"], "console_session_revoked")
        self.assertNotIn("sold", denied.text)

    def test_revision_change_during_inspection_and_before_page_delivery(self):
        receipt, page = self.start(QUERY)

        def change():
            self.session.inspect_readable.side_effect = None
            self.measure["visibility"] = "hidden"
            self.rules["calculations"] = []
            self.save(self.model, self.rules)
            return fixture.readable("duckdb")

        self.session.inspect_readable.side_effect = change
        for response in (
            self.client.get(self.discover),
            self.client.get(self.discover + "?expected_revision=1"),
            self.client.get(self.manifest),
            self.client.post(self.execute, json=QUERY),
            self.client.get(page),
        ):
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json()["error"]["code"], "model_revision_conflict")
        self.assertEqual(self.client.delete(receipt["executionUrl"]).status_code, 200)
        self.assertEqual(len(self.statements), 1)

    def test_grant_loss_on_discovery_and_page_delivery(self):
        receipt, page = self.start(QUERY)
        self.access.check_permissions.assert_called_with(
            "author",
            self.connection,
            TargetOperation.MODEL_READ,
            expected=self.binding,
            expected_permissions=self.rights,
        )

        def revoke(*args, **kwargs):
            self.access.check_operation.side_effect = ConnectionNotFoundError("Revoked")
            return ((42,),)

        self.lease.page.side_effect = revoke
        reply = self.client.get(page)
        self.assertEqual(reply.status_code, 403, reply.text)
        self.assertNotIn("rows", reply.text)
        self.assertEqual(self.client.delete(receipt["executionUrl"]).status_code, 200)
        self.access.check_operation.side_effect = None

        def changed(*args, **kwargs):
            if kwargs.get("expected_permissions"):
                raise ConnectionNotFoundError("Revoked")
            return self.binding, self.rights

        self.access.check_permissions.side_effect = changed
        self.assertEqual(self.client.get(self.discover).status_code, 404)
        self.assertEqual(self.client.get(self.manifest).status_code, 404)
        denied = self.client.post(self.execute, json=QUERY)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["error"]["code"], "console_connection_revoked")
        self.assertEqual(len(self.statements), 1)
