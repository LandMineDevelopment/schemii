"""One saved rate through Explore, shared dashboard delivery and contributor CSV."""

import csv
import json
import sys
from contextlib import closing
from decimal import Decimal
from functools import partial
from math import isclose
from secrets import token_urlsafe

from fastapi.testclient import TestClient

import adapter_fixtures as inputs
from model_relationships import execution_rows, explore_rows
from schemii.common.backends.placement import Locality
from working_reviews import stage

MODELS = "/schemoo/models"
DASHBOARDS = "/schemer/dashboards"
REGION = dict(table="fact", column="region")
DAY = dict(table="fact", column="sold_on")
DETAIL = [
    REGION,
    dict(table="fact", column="units"),
    dict(table="fact", column="visits"),
]
FILTERS = [dict(conditions=[dict(table="fact", column="item", operator="lt", value=5)])]
WEIGHTED = 10 / 92
STAGES = ("save", "direct", "explore", "preview", "export", "contributors", "refusals")
# Cell, row, column and grand totals over six non-NULL units in four cells.
PIVOTS = {
    "matrix": [[1, 1, 6, 10], [5, 9, 6, 10], [4, 9, 4, 10], [0, 0, 6, 10]],
    "avg": [
        [1 / 2, 1 / 2, 6 / 5, 10 / 6], [5 / 2, 3, 6 / 5, 10 / 6],
        [4, 3, 4, 10 / 6], [0, 0, 6 / 5, 10 / 6],
    ],
    "count_distinct": [[2, 2, 3, 3], [2, 2, 3, 3], [1, 2, 1, 3], [1, 1, 3, 3]],
}


def model_request(catalog):
    (table,) = (t for t in catalog["tables"] if t["name"] == "conversions")
    assert table["primaryKey"] == ["tenant", "item"]
    # An optional scope is forced by every leaf even without a viewer selection.
    scope = dict(
        id="eligible",
        kind="required",
        requirement="optional",
        rowBehavior="require_matching",
        alternatives=[
            dict(
                id="included",
                conditions=[dict(table="fact", column="eligible", value=1)],
            )
        ],
    )
    measures = [
        dict(
            id=key,
            label=key.title(),
            visibility="visible",
            aggregate="sum",
            additivity="additive",
            input=dict(table="fact", column=key, family="integer"),
            factKey=["tenant", "item"],
            dimensions=[REGION, DAY],
            requiredScopeIds=["eligible"],
        )
        for key in ("units", "visits")
    ]
    for key, label in (("avg", "Average units"), ("count_distinct", "Distinct units")):
        measures.append(dict(measures[0], id=key, label=label, aggregate=key, additivity="non_additive"))
    rate = dict(
        id="rate",
        label="Rate",
        visibility="visible",
        operation="ratio",
        numeratorId="units",
        denominatorId="visits",
        denominatorGrain="group",
        filterScope="filtered",
        units="units per visit",
        displayFormat="percent",
    )
    relative = dict(
        rate,
        id="relative",
        label="Relative",
        operation="percent_of_total",
        numeratorId="rate",
        denominatorId="rate",
        denominatorGrain="total",
    )
    node = dict(id="fact", table="conversions", label="Fact")
    definition = dict(
        root="fact",
        nodes=[node],
        scopes=[scope],
        measures=measures,
        calculations=[rate, relative],
    )
    binding = {
        k: catalog[k] for k in ("connectionId", "database", "namespace", "sourceToken")
    }
    return dict(
        **binding,
        name="Conversions",
        catalogFingerprint=catalog["fingerprint"],
        definition=definition,
    )


def save(api, author, fixture, reader):
    source = dict(connection_id=reader["id"], namespace=fixture.namespace)
    catalog = api(author, "GET", "/schemoo/catalog", params=source)
    created = api(author, "POST", MODELS, model_request(catalog), 201)
    model = api(author, "GET", MODELS + "/" + created["id"])
    revision = model["revision"]
    rate = dict(id="rate", modelRevision=revision)
    relative = dict(id="relative", modelRevision=revision)
    kpi = dict(
        id="kpi",
        title="Conversion rate",
        kind="kpi",
        measure=rate,
        reportFilters=FILTERS,
    )
    grouped = dict(
        kpi, id="grouped", title="By region", kind="bar", dimensions=[REGION], limit=1
    )
    comparison = dict(
        grouped,
        id="relative",
        title="Relative rate",
        measure=relative,
        detailFields=DETAIL,
    )
    units = dict(id="units", modelRevision=revision)
    trend = dict(
        grouped, id="trend", title="Units by month", kind="line", measure=units,
        dimensions=[DAY], detailFields=DETAIL, timeAnalysis=dict(
            DAY, granularity="month", timezone="America/New_York",
            comparison="previous_period", runningTotal=True,
        ),
    )
    pivot = dict(
        grouped, id="matrix", title="Units by region and date", kind="pivot", measure=units,
        dimensions=[REGION, DAY], detailFields=DETAIL,
    )
    mean, distinct = dict(units, id="avg"), dict(units, id="count_distinct")
    request = dict(
        name="Rates",
        modelId=model["id"],
        modelRevision=revision,
        tiles=[kpi, grouped, trend, pivot, dict(pivot, id="avg", title="Average", measure=mean),
               dict(pivot, id="count_distinct", title="Distinct", measure=distinct), comparison],
    )
    saved = api(author, "POST", DASHBOARDS, request, 201)
    dashboard = api(author, "GET", DASHBOARDS + "/" + saved["id"])
    assert (
        dashboard["modelId"] == model["id"] and dashboard["modelRevision"] == revision
    )
    assert [t["measure"] for t in dashboard["tiles"]] == [rate, rate, units, units, mean, distinct, relative]
    return model, dashboard


def ratio(value, expected):
    # Exact decimal results may arrive as text. Require binary64 agreement.
    assert type(value) in (str, float) and isclose(
        float(value), expected, rel_tol=1e-14
    )


def groups(rows, *, divisor=1, empty=None):
    east, west, zero = sorted(rows)
    assert [east[0], west[0]] == ["East", "West"] and zero == ["Zero", empty]
    assert len(east) == len(west) == 2
    ratio(east[1], (1 / 2) / divisor)
    ratio(west[1], (9 / 90) / divisor)


def direct_query(api, author, model, pin):
    path = MODELS + "/" + model["id"]
    query = dict(expectedRevision=model["revision"])
    # The public API accepts the measure scope, without the additional report filter.
    catalog = api(
        author,
        "GET",
        path + "/measures",
        params={"expected_revision": model["revision"]},
    )
    assert catalog["modelRevision"] == pin["modelRevision"]
    assert pin["id"] in {item["id"] for item in catalog["measures"]}
    run = api(author, "POST", path + "/executions", dict(measure=pin), 201)
    assert run["measure"] == pin and run["completeness"] == "single_aggregate"
    prefix = "/api/v1/common/query-executions/"
    assert run["executionUrl"].startswith(prefix)
    direct = execution_rows(api, author, run["executionUrl"].removeprefix(prefix))
    _, unfiltered = explore_rows(
        api, author, path, dict(query, explore=dict(measure=pin))
    )
    assert direct == unfiltered
    ratio(direct[0][0], 210 / 94)


def explore(api, author, model, pin, engine):
    path = MODELS + "/" + model["id"]
    query = dict(expectedRevision=model["revision"])
    selection = dict(measure=pin, reportFilters=FILTERS)
    plan, rows = explore_rows(api, author, path, dict(query, explore=selection))
    ((value,),) = rows
    ratio(value, WEIGHTED)
    assert plan["engine"] == engine and plan["activeScopes"] == ["eligible"]
    info = plan["measure"]
    assert info["id"] == pin["id"] and info["modelRevision"] == pin["modelRevision"]
    assert info["grain"] == dict(table="fact", keyCount=2)
    assert info["componentIds"] == ["units", "visits"]
    assert info["effectiveScopes"] == [
        dict(id="eligible", alternativeId="included", requiredByMeasure=True)
    ]
    _, rows = explore_rows(
        api, author, path, dict(query, explore=dict(selection, fields=[REGION]))
    )
    groups(rows)


def preview(viewer, path, body):
    response = viewer.post("/api/v1" + path + "/executions/stream", json=body)
    assert response.status_code == 200 and response.headers["content-type"].startswith(
        "application/x-ndjson"
    )
    start, execution, *events, end = map(json.loads, response.iter_lines())
    assert (
        start["type"] == "start"
        and not start["tileErrors"]
        and start["limits"]["rows"] == 1
    )
    assert (
        execution["type"] == "execution"
        and execution["executionId"]
        and end == {"type": "end"}
    )
    assert [t["tileId"] for t in start["tiles"]] == ["kpi", "grouped", "trend", *PIVOTS, "relative"]
    for event in events:
        if event["type"] == "error":
            code = event.get("code")
            if code in {"invalid_pivot_result", "pivot_too_large", "snapshot_denied", "snapshot_limit"}:
                print("Metric preview refused:", code, file=sys.stderr, flush=True)
            raise AssertionError("Expected all seven previews")
    assert len(events) == 2 * len(start["tiles"])
    for index, tile in enumerate(start["tiles"]):
        page, done = events[2 * index : 2 * index + 2]
        assert (
            page["type"] == "rows"
            and done["type"] == "complete"
            and done["rowCount"] == 1
        )
        assert page["tileId"] == done["tileId"] == tile["tileId"]
        assert done["snapshotAt"] == start["snapshotAt"]
        assert done["limitReached"] is (index != 0) and done["reason"] == (
            "row_limit" if index else None
        )
        plan = tile["plan"]
        assert "sql" not in plan and "measure" not in plan
        # The forced eligibility rule is not an offered dashboard control.
        assert plan["filterCoverage"] == {"policyApplied": True, "prompts": []}
        (row,) = page["rows"]
        if tile["tileId"] == "kpi":
            assert plan["scalar"] and len(row) == 1
            assert plan["kpiPresentation"] == {
                "units": "units per visit", "displayFormat": "percent"
            }
            ratio(row[0], WEIGHTED)
        elif tile["tileId"] in PIVOTS:
            assert plan["pivot"]["grandTotal"] and plan["drillAvailable"]
            assert row[:2] == ["East", "2024-02-29"]
            pivot_values(row, PIVOTS[tile["tileId"]][0])
        elif tile["tileId"] == "trend":
            assert plan["timeDimensionIndex"] == 0 and plan["drillAvailable"]
            assert row[0] == "2024-02-01" and float(row[1]) == float(row[-1]) == 6
            assert row[2:5] == [None, None, None]
        else:
            assert "kpiPresentation" not in plan
            assert plan["rowLimit"] == 1 and row[:-1] == ["East"]
            ratio(row[-1], 1 / 2 if tile["tileId"] == "grouped" else (1 / 2) / WEIGHTED)
    return start["tiles"][-1]["plan"]["drillComponents"]


def download(viewer, path, body, labels):
    response = viewer.post("/api/v1" + path + "/export", json=body)
    assert (
        response.status_code == 200
        and response.headers["x-schemer-snapshot"] == "fresh"
    )
    assert response.headers["content-type"].startswith("text/csv")
    header, *rows = csv.reader(response.iter_lines(), strict=True)
    assert header == labels
    return rows


def pivot_values(row, totals, *, export=False):
    for value, expected in zip(row[2:6], totals, strict=True):
        if export:
            value = value.removeprefix("'")
        if isinstance(expected, float):
            ratio(value, expected)
        else:
            assert Decimal(value) == expected
    assert list(map(int, row[6:])) == [3, 2, 1, 0, 0, 0, 0, 0, 0, 0, 4]


def pivot_contributors(viewer, path, body, csv_null):
    # The preview contains only East. Grand totals and CSV cover every
    # matching fact, including distinct West items with identical values.
    labels = [
        "row", "column", "value", "rowTotal", "columnTotal", "grandTotal",
        "rowCount", "columnCount", "cellPresent", "rowIsNull", "columnIsNull",
        "valueIsNull", "rowTotalIsNull", "columnTotalIsNull", "grandTotalIsNull",
        "oversized", "occupiedCount",
    ]
    for tile, expected in PIVOTS.items():
        rows = download(viewer, path + "/" + tile, body, labels)
        assert [row[:2] for row in rows] == [
            ["East", "2024-02-29"], ["West", "2024-02-29"],
            ["West", "2024-03-01"], ["Zero", "2024-02-29"]
        ]
        for row, totals in zip(rows, expected, strict=True):
            pivot_values(row, totals, export=True)
    east = [["East", "1", "2"], ["East", "0", csv_null]]
    february = east + [["West", "4", "40"], ["West", "1", "10"], ["Zero", "0", "0"]]
    march = [["West", "4", "40"]]
    region, day = dict(REGION, value="East"), dict(DAY, value="2024-02-29")
    for scope, dimensions, facts in [
        ("cell", [region, day], east), ("row", [region], east),
        ("column", [day], february), ("grand", [], february + march),
    ]:
        point = dict(pivotScope=scope, dimensions=dimensions, measureIndex=0)
        drill = dict(body, selection=point)
        for tile in (PIVOTS if scope == "grand" else ("matrix",)):
            detail = download(viewer, path + "/" + tile, drill, ["Fact.region", "Fact.units", "Fact.visits"])
            assert sorted(detail) == sorted(facts)
    return drill


def march_contributors(viewer, path, body):
    # The one-row preview ends on leap day. March still compares against
    # February, accumulates both months and drills into its own facts only.
    labels = ["Fact.sold_on", "Units", "Units · Previous period", "Units · Change",
              "Units · Change (%)", "Units · Running total"]
    feb, mar = download(viewer, path, body, labels)
    assert feb[0] == "2024-02-01" and mar[0] == "2024-03-01"
    # Managed CSV protects numeric-looking text, including exact decimals.
    current, previous, change, percent, total = [value.removeprefix("'") for value in mar[1:]]
    assert list(map(Decimal, [current, previous, change, total])) == [4, 6, -2, 10]
    ratio(percent, -100 / 3)
    point = dict(dimensions=[dict(DAY, value=mar[0])], measureIndex=0)
    drill = dict(body, selection=point)
    rows = download(viewer, path, drill, ["Fact.region", "Fact.units", "Fact.visits"])
    assert rows == [["West", "4", "40"]]
    return drill


def contributors(viewer, path, body, components, csv_null):
    # The clicked group contributes a different pair of rows to each SUM.
    # Both total components must also return the off-preview West and Zero facts.
    east = [["East", "1", "2"]]
    units = east + [["East", "0", csv_null]]
    visits = east + [["East", csv_null, "0"]]
    other = [
        ["West", "4", "40"],
        ["West", "4", "40"],
        ["West", "1", "10"],
        ["Zero", "0", "0"],
    ]
    expected = [
        ("Units", "Numerator / Numerator", "group", units),
        ("Visits", "Numerator / Denominator", "group", visits),
        ("Units", "Denominator / Numerator", "total", units + other),
        ("Visits", "Denominator / Denominator", "total", visits + other),
    ]
    point = dict(measureIndex=0, dimensions=[dict(REGION, value="East")])
    assert len(components) == len(expected)
    for index, (label, role, grain, facts) in enumerate(expected):
        component = components[index]
        assert component == dict(
            componentIndex=index, label=label, role=role, grain=grain
        )
        drill = dict(
            body, selection=dict(point, componentIndex=component["componentIndex"])
        )
        rows = download(
            viewer, path, drill, ["Fact.region", "Fact.units", "Fact.visits"]
        )
        assert sorted(rows) == sorted(facts)
    return drill


def exercise(api, admin, author, viewer, fixture, reader, timings):
    with stage(timings, "save"):
        login = dict(username=fixture.engine + "-author", password=token_urlsafe())
        account = dict(
            **login,
            display_name="Author",
            **inputs.access(reader, managed=fixture.seed is not None),
        )
        api(admin, "POST", "/admin/accounts", account, 201)
        api(author, "POST", "/auth/login", login)
        model, dashboard = save(api, author, fixture, reader)
        access = partial(
            inputs.dashboard_access, reader, dashboard, fixture, can_export=True
        )
        login = dict(username=fixture.engine + "-viewer", password=token_urlsafe())
        account = api(
            admin,
            "POST",
            "/admin/accounts",
            dict(**login, display_name="Viewer", **access(can_drill=True)),
            201,
        )
        assert api(viewer, "POST", "/auth/login", login)["capabilities"] == [
            "schemer:access"
        ]
        path = DASHBOARDS + "/" + dashboard["id"]
        body = dict(expectedRevision=dashboard["revision"])
        grouped, relative = path + "/tiles/grouped", path + "/tiles/relative"
        pin = dashboard["tiles"][0]["measure"]
    with stage(timings, "direct"):
        direct_query(api, author, model, pin)
    with stage(timings, "explore"):
        explore(api, author, model, pin, fixture.engine)
    with stage(timings, "preview"):
        components = preview(viewer, path, body)
    with stage(timings, "export"):
        ((value,),) = download(viewer, path + "/tiles/kpi", body, ["Rate"])
        ratio(value, WEIGHTED)
        groups(
            download(viewer, grouped, body, ["Fact.region", "Rate"]),
            empty=fixture.report_csv_null,
        )
        groups(
            download(viewer, relative, body, ["Fact.region", "Relative"]),
            divisor=WEIGHTED,
            empty=fixture.report_csv_null,
        )
    with stage(timings, "contributors"):
        matrix = path + "/tiles/matrix"
        grand = pivot_contributors(viewer, path + "/tiles", body, fixture.report_csv_null)
        trend = path + "/tiles/trend"
        march = march_contributors(viewer, trend, body)
        drill = contributors(
            viewer, relative, body, components, fixture.report_csv_null
        )
    with stage(timings, "refusals"):
        api(admin, "PATCH", "/admin/accounts/" + account["id"], access(can_drill=False))
        api(viewer, "POST", matrix + "/export", grand, 403)
        api(viewer, "POST", trend + "/export", march, 403)
        denied = api(viewer, "POST", relative + "/export", drill, 403)
        assert denied["error"]["code"] == "report_action_forbidden"
        update = dict(
            name="Revised",
            expectedRevision=model["revision"],
            definition=model["definition"],
        )
        model_path = MODELS + "/" + model["id"]
        changed = api(author, "PUT", model_path, update)
        assert changed["revision"] == model["revision"] + 1
        stale = api(viewer, "POST", grouped + "/export", body, 409)
        assert stale["error"]["code"] == "model_revision_conflict"
        # Even a caller using the new model revision cannot reuse the old measure pin.
        old = dict(measure=dashboard["tiles"][0]["measure"], reportFilters=FILTERS)
        query = dict(expectedRevision=changed["revision"], explore=old)
        stale = api(author, "POST", model_path + "/plan", query, 409)
        assert stale["error"]["code"] == "measure_revision_conflict"
        api(viewer, "POST", "/auth/logout")
        api(author, "POST", "/auth/logout")


def check(api, origin, timings):
    with inputs.authenticated_clients(api, origin) as (admin, author):
        registry = admin.app.state.services.backends
        registered = {
            item.backend
            for locality in Locality
            for item in registry.for_locality(locality)
        }
        assert registered and registered == {f.engine for f in inputs.FIXTURES}
        options = dict(
            base_url=origin, headers={"Origin": origin}, follow_redirects=False
        )
        with closing(TestClient(admin.app, **options)) as viewer:
            viewer.portal = admin.portal
            for fixture, reader, _ in inputs.fixtures(api, admin, writers=False):
                assert fixture.engine not in timings
                print(f"metric provider: {fixture.engine}", file=sys.stderr, flush=True)
                cases = timings[fixture.engine] = {}
                exercise(api, admin, author, viewer, fixture, reader, cases)
                assert tuple(cases) == STAGES
    assert timings.keys() == registered
