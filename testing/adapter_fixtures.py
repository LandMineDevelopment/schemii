"""Launcher-owned inputs and independent expectations for the public adapter cases."""

import json
import os
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, contextmanager
from copy import copy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from secrets import token_urlsafe
from time import monotonic

from schemii.common.backends import TargetOperation as Op

ROOT = Path("/run/schemii/managed")
SNAPSHOTS = "/admin/schemii-snapshots"
CAPS = ["schemii:access", "schemoo:access", "schemer:access", "schemer:author"]
FILE_GRANTS = dict(allow_schema_changes=True, allow_schema_apply=True, allow_import=True)
SNAPSHOT = frozenset({Op.ASSIGN_ROLE, Op.TEST_CONNECTION, Op.INSPECT_CATALOG, Op.BROWSE_ROWS,
                      Op.LIST_NAMESPACES, Op.INSPECT_READABLE, Op.CONSOLE_READ, Op.CSV_EXPORT, Op.EXPLAIN,
                      Op.MODEL_READ, Op.REPORT_READ, Op.REPORT_EXPORT, Op.AI_READ})
WORKING = SNAPSHOT | {Op.AI_WRITE, Op.UPDATE_ROW, Op.MIGRATION_REVIEW, Op.MIGRATION_APPLY, Op.BULK_IMPORT}
SERVER = SNAPSHOT | {Op.RAW_SESSION, Op.BULK_IMPORT, Op.AI_WRITE, Op.MIGRATION_REVIEW, Op.MIGRATION_APPLY}
DUCKDB = SNAPSHOT - {Op.EXPLAIN}

# Both references omit the parent columns. Neither component alone identifies a page.
SEED = (
    "CREATE TABLE notes(id INTEGER PRIMARY KEY, title TEXT NOT NULL)",
    "INSERT INTO notes VALUES (1,'one'),(2,'Café'),(3,'three')",
    "CREATE TABLE pages(page INTEGER NOT NULL, book INTEGER NOT NULL, PRIMARY KEY(book, page))",
    """CREATE TABLE links(book INTEGER NOT NULL, src INTEGER NOT NULL, dst INTEGER NOT NULL DEFAULT 2,
                          PRIMARY KEY(book, src, dst),
                          FOREIGN KEY(book, src) REFERENCES pages,
                          FOREIGN KEY(book, dst) REFERENCES pages)""",
    "INSERT INTO pages(book, page) VALUES (7, 1), (7, 2), (8, 1), (8, 2)",
    "INSERT INTO links(book, src) VALUES (7, 1)",
)

# Only the metric suite gets this table. Both key parts repeat. The two
# identical West contributions are distinct facts. The last two rows are
# excluded independently by the measure scope and the report filter.
METRIC_SEED = (
    """CREATE TABLE conversions(tenant INTEGER NOT NULL, item INTEGER NOT NULL,
            region TEXT NOT NULL, units INTEGER, visits INTEGER, eligible INTEGER NOT NULL,
            sold_on DATE NOT NULL, PRIMARY KEY (tenant, item))""",
    """INSERT INTO conversions VALUES
        (1,1,'East',1,2,1,'2024-02-29'), (1,2,'East',0,NULL,1,'2024-02-29'), (2,1,'East',NULL,0,1,'2024-02-29'),
        (2,2,'West',4,40,1,'2024-03-01'), (1,3,'West',4,40,1,'2024-03-01'), (2,3,'West',1,10,1,'2024-03-01'),
        (1,4,'Zero',0,0,1,'2024-02-29'), (2,4,'East',100,1,0,'2024-02-29'), (1,5,'West',200,2,1,'2024-03-01')""",
)


def dashboard_request(model, chart_id):
    fields = model["explore"]["fields"]
    book, src, dst = fields
    tiles = [
        dict(id="detail", kind="detail", title="Links", detailFields=fields),
        dict(id=chart_id, kind="bar", title="Sources", dimensions=[book], detailFields=fields,
             measures=[dict(src, aggregate="count_distinct")]),
        dict(id="group", kind="aggregate", title="Links by book", dimensions=[book],
             measures=[dict(src, aggregate="count"), dict(dst, aggregate="count_distinct")]),
        dict(id="total", kind="kpi", title="Destinations", measures=[dict(dst, aggregate="count")]),
    ]
    return dict(name="Pages", modelId=model["id"], modelRevision=model["revision"], tiles=tiles)


def number_scope_request(base, keys):
    request = dict(base, name="Required book number")
    definition = request["definition"]
    # Both pages match book 7. The link's summary should still total 7 on each page.
    definition["edges"][0] = dict(id="book", kind="logical", source="link", target="src",
                                  sourceColumn="book", targetColumn="book")
    total = dict(id="total", label="Total", operation="sum", column="book")
    summary = dict(kind="aggregate", source="link", groupBy=keys["links"], outputs=[total])
    definition["nodes"].append(dict(id="summary", table="links", label="Summary", derivation=summary))
    request["explore"]["fields"] = [dict(table="src", column="book"), dict(table="summary", column="total")]
    alternative = dict(id="by-book", inputs=[dict(id="book", type="number", label="Book")],
                       conditions=[dict(table=t, column="book", parameterId="book") for t in ("link", "src")])
    definition["scopes"] = [dict(id="books", kind="required", rowBehavior="keep_unmatched", alternatives=[alternative])]
    definition["measures"] = [dict(id="pages", label="Page total", visibility="visible", aggregate="sum",
        input=dict(table="src", column="book", family="integer"), factKey=keys["pages"], additivity="additive")]
    return request


def add_column(document):
    from schemii.common.backends.design import DesignColumn

    edited = document.model_copy(deep=True)
    notes = next(t for t in edited.tables if t.name == "notes")
    notes.columns.append(DesignColumn(id="col_" + "a" * 32, name="memo", data_type="text"))
    return edited


def replace_table(document):
    from schemii.common.backends.design import DefinitionEdit

    sql = "CREATE TABLE notes(id INTEGER PRIMARY KEY, title TEXT NOT NULL, memo TEXT)"
    return (DefinitionEdit(kind="table", name="notes", sql=sql),)


def json_plan(plan, analyzed):
    assert ("Actual Rows" if analyzed else "Node Type") in plan.rows[0][0][0]["Plan"]


def detail_plan(plan, analyzed):
    assert not analyzed and [c.name for c in plan.columns] == ["id", "parent", "notused", "detail"]
    assert plan.rows and all(row[3] for row in plan.rows)


def seed_snapshot(path, statements):
    # Each CLI invocation executes one complete statement and fails on a SQL error.
    for statement in statements:
        subprocess.run([sys.executable, "-m", "sqlite3", path, statement], check=True, stdout=subprocess.DEVNULL)


def snapshot_reference(api, admin, path):
    manifest = json.loads(Path("/run/schemii/snapshots/manifest.json").read_bytes())
    source, = (s for s in manifest["snapshots"] if s["label"] == "Notes")
    assert source["sha256"] == sha256(path.read_bytes()).hexdigest()
    available = api(admin, "GET", SNAPSHOTS + "/available")["snapshots"]
    item, = (s for s in available if s["label"] == "Notes")
    assert item["snapshotId"] == source["snapshot_id"] and item["generation"] == source["generation"] == 1
    return dict(snapshotId=item["snapshotId"], generation=item["generation"])


def seed_duckdb(path, statements):
    assert path == ROOT / "duckdb"
    subprocess.run([sys.executable, "-m", "schemii.common.duckdb.operator"],
                   input=";\n".join(statements), text=True, check=True)


def duckdb_reference(api, admin, path):
    actor = api(admin, "GET", "/auth/me")["user"]["id"]
    files = admin.app.state.services.connections.managed_files("duckdb")
    item, = files.list_available(actor)
    assert item.mode == "read_only" and item.snapshot_id.startswith("resource_")
    return dict(backend="duckdb", profileVersion=1, resourceId=item.snapshot_id, generation=item.generation)


@dataclass(frozen=True)
class Fixture:
    engine: str
    namespace: str
    reads: frozenset
    writes: frozenset
    slots: int
    edit: Callable | None
    plan: Callable | None
    analyze: bool
    list_aggregate: bool
    cast_instants: bool
    counted_pages: bool
    report_csv_null: str
    extra_values: str = ""
    extra_cells: tuple = ()
    seed: Callable | None = None
    reference: Callable | None = None


FIXTURES = (
    Fixture("postgresql", "public", SERVER, SERVER, 4, add_column, json_plan,
            analyze=True, list_aggregate=True, cast_instants=True, counted_pages=False, report_csv_null="",
            extra_values=""", 'NaN'::float8, 'Infinity'::float8, '-Infinity'::float8, 'NaN'::text,
                ARRAY[9007199254740993::bigint], '{"score":9007199254740993,"flag":true}'::jsonb""",
            extra_cells=("NaN", "Infinity", "-Infinity", "NaN", ["9007199254740993"],
                         {"score": "9007199254740993", "flag": True})),
    Fixture("sqlite", "main", SNAPSHOT, WORKING, 2, replace_table, detail_plan,
            analyze=False, list_aggregate=False, cast_instants=False, counted_pages=True, report_csv_null=r"\N",
            seed=seed_snapshot, reference=snapshot_reference),
    Fixture("duckdb", "main", DUCKDB, DUCKDB, 2, None, None,
            analyze=False, list_aggregate=False, cast_instants=True, counted_pages=True, report_csv_null=r"\N",
            seed=seed_duckdb, reference=duckdb_reference),
)


def mounted_files():
    assert os.statvfs(ROOT).f_flag & os.ST_RDONLY
    assert set(ROOT.iterdir()) == {ROOT / f.engine for f in FIXTURES if f.seed}
    for f in FIXTURES:
        if f.seed:
            path = ROOT / f.engine
            assert not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1
            assert 0 < path.stat().st_size <= 64 * 1024**2
            yield f


def register(api, admin, fixture, *, working=False):
    reference = fixture.reference(api, admin, ROOT / fixture.engine)
    stale = dict(reference, generation=reference["generation"] + 1)
    assert api(admin, "POST", SNAPSHOTS, stale, 409)["error"]["code"] == "snapshot_stale"

    def save():
        profile = api(admin, "POST", SNAPSHOTS, reference, 201)
        assert reference.items() <= profile.items()
        assert profile["backend"] == fixture.engine and profile["profileVersion"] == 1
        return profile

    reader = save()
    if working:
        path = "/admin/schemii-working-copies"
        copies = api(admin, "GET", path + "/available")["workingCopies"]
        item, = (c for c in copies if c["label"] == "Notes")
        second = api(admin, "POST", path, dict(writableId=item["writableId"]), 201)
    else:
        second = save()
        assert reader["name"] == second["name"]
    assert reader["id"] != second["id"]
    return reader, second


def fixtures(api, admin, *, writers):
    def server(role, password):
        body = dict(name=role, host="127.0.0.1", database="conformance", username=role,
                    password=password, sslMode="disable")
        return api(admin, "POST", "/admin/schemii-connections", body, 201)

    writer, reader = Path("/run/logins").read_text().splitlines()
    if writers:
        check_demo(admin.app.state, writer)
    remote, = (f for f in FIXTURES if not f.seed)
    yield remote, server("reader", reader), server("writer", writer) if writers else None
    for fixture in mounted_files():
        yield fixture, *register(api, admin, fixture, working=writers and Op.UPDATE_ROW in fixture.writes)


def access(*profiles, managed, writer=None):
    grants = [dict(owner_id=p["ownerId"], connection_id=p["id"], allow_authoring=True,
                   allow_analytics=managed, allow_ai=managed, allow_row_updates=p is writer,
                   **(FILE_GRANTS if p is writer else {})) for p in profiles]
    return dict(direct_access=dict(capabilities=CAPS, connections=grants))


def dashboard_access(reader, dashboard, fixture, *, can_drill=False, can_export=False):
    connection = dict(owner_id=reader["ownerId"], connection_id=reader["id"],
                      allow_authoring=False, allow_analytics=fixture.seed is not None)
    grant = dict(dashboard_id=dashboard["id"], owner_id=dashboard["ownerId"],
                 connection_id=reader["id"], connection_owner_id=reader["ownerId"],
                 can_drill=can_drill, can_export=can_export)
    return dict(direct_access=dict(capabilities=["schemer:access"], connections=[connection], dashboards=[grant]))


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


def setup_admin(api, admin, root):
    body = dict(**root, display_name="Admin", setup_token=os.environ["SCHEMII_SETUP_TOKEN"])
    assert api(admin, "POST", "/auth/setup", body)["is_admin"]


@contextmanager
def authenticated_clients(api, origin):
    """One authenticated in-memory metadata store and separate cookie jars."""
    from fastapi.testclient import TestClient
    from schemii.main import app

    options = dict(base_url=origin, headers={"Origin": origin}, follow_redirects=False)
    with TestClient(app, **options) as admin, closing(TestClient(app, **options)) as user:
        user.portal = admin.portal
        setup_admin(api, admin, dict(username="admin", password=token_urlsafe()))
        yield admin, user


class ManagedProgress:
    """Pass only the progress cursor and monotonic origin to the restarted worker."""

    STEPS = frozenset("""
        settings-open settings-close application-open application-close admin-setup admin-login
        workers worker-spawn startup-ready worker-stop pool-join provider competing-start stale-recovery
        register-profiles grant-reader clients-open clients-close
        reader-login discovery diagram model-discovery model-catalog model-save model-drift model-rows
        model-number-scope shared-dashboard alias-reject dashboard-read shared-drill shared-export
        shared-revoke viewer-logout
        assistant-denied assistant-schemoo assistant-schemer assistant-revoke alias-grant reader-logout
    """.split())

    def __init__(self):
        self.started = monotonic()
        self.stage = "registration"
        self.engine = self.provider_started = self.last_completed = None

    def emit(self, step, *, complete=False):
        if self.stage not in ("registration", "restart") or step not in self.STEPS:
            raise ValueError("Unknown managed step")
        now = monotonic()
        if complete:
            self.last_completed = f"{self.stage}/{self.engine or '-'}/{step}"
        provider_ms = None if self.engine is None else round((now - self.provider_started) * 1000, 3)
        event = dict(suite="managed-files", event="complete" if complete else "start",
                     stage=self.stage, engine=self.engine, step=step, last_completed=self.last_completed,
                     elapsed_ms=round((now - self.started) * 1000, 3), provider_elapsed_ms=provider_ms)
        # Write each short line in one operation even when two workers share the pipe.
        sys.stderr.write(json.dumps(event) + "\n")
        sys.stderr.flush()

    @contextmanager
    def step(self, name):
        self.emit(name)
        yield
        self.emit(name, complete=True)

    def begin_provider(self, engine):
        if engine not in {f.engine for f in FIXTURES if f.seed}:
            raise ValueError("Unknown managed engine")
        self.engine, self.provider_started = engine, monotonic()
        self.emit("provider")

    @contextmanager
    def provider(self, engine):
        self.begin_provider(engine)
        try:
            yield self.step
            self.emit("provider", complete=True)
        finally:
            self.engine = self.provider_started = None

    @contextmanager
    def resource(self, name, manager):
        self.emit(name + "-open")
        with manager as resource:
            self.emit(name + "-open", complete=True)
            yield resource
            self.emit(name + "-close")
        self.emit(name + "-close", complete=True)


def persistent_files(api, admin, root, progress):
    with progress.step("admin-setup"):
        setup_admin(api, admin, root)
    files = {}
    for fixture in mounted_files():
        with progress.provider(fixture.engine) as step:
            with step("register-profiles"):
                reader, alias = register(api, admin, fixture)
            with step("grant-reader"):
                login = dict(username=fixture.engine + "-reader", password=token_urlsafe())
                body = dict(**login, display_name="Reader", **access(reader, managed=True))
                account = api(admin, "POST", "/admin/accounts", body, 201)
                files[fixture.engine] = reader, alias, login, account["id"]
    return files


def _reopen_file(api, app, origin, root, registration, progress):
    from fastapi.testclient import TestClient
    from model_relationships import reopen_file

    progress.emit("worker-spawn", complete=True)
    fixture, = (f for f in mounted_files() if f.engine == progress.engine)
    with closing(TestClient(app, base_url=origin, headers={"Origin": origin}, follow_redirects=False)) as admin:
        with progress.step("admin-login"):
            api(admin, "POST", "/auth/login", root)
        reopen_file(api, admin, origin, fixture, registration, progress)
    progress.emit("worker-stop")


def _restart_files(api, origin, app, root, files, progress):
    # Parallel clients share the single restarted server, never startup recovery.
    engines = tuple(f.engine for f in mounted_files())
    assert len(engines) == len(files) and set(engines) == files.keys()
    jobs, failure = {}, None
    with ThreadPoolExecutor(max_workers=2) as pool:
        for engine in engines:
            worker = copy(progress)
            worker.begin_provider(engine)
            worker.emit("worker-spawn")
            try:
                job = pool.submit(_reopen_file, api, app, origin, root, files[engine], worker)
            except Exception as error:
                failure = error
                break
            jobs[job] = worker
        for job in as_completed(jobs):
            try:
                job.result()
            except Exception as error:
                if failure is None:
                    failure = error
                continue
            worker = jobs[job]
            worker.emit("worker-stop", complete=True)
            worker.emit("provider", complete=True)
            progress.last_completed = worker.last_completed
        progress.emit("pool-join")
    progress.emit("pool-join", complete=True)
    if failure is not None:
        raise failure


def _restarted(api, origin, env, root, files, progress):
    from working_claims import application

    with progress.resource("application", application(origin, env)) as (admin, _, _):
        with admin.app.state.services.metadata.connection_factory() as db:
            row = db.execute("SELECT document->>'status' AS status FROM metadata.ai_conversations WHERE id='startup-proof'").fetchone()
            assert row["status"] == "failed"
        progress.emit("startup-ready", complete=True)
        _restart_files(api, origin, admin.app, root, files, progress)


def check_store_contention(origin, key):
    from schemii.common.backends.files import WorkingError
    from working_claims import application, settings

    # Different metadata databases admit both servers. The same underlying
    # physical store must still refuse a second owner before any native open.
    try:
        with application(origin, settings("claims", key)):
            raise AssertionError("second deployment accepted a shared writable store")
    except WorkingError as error:
        assert error.code == "working_busy"


def check_managed(api, origin, timings):
    from datetime import datetime, timezone
    from schemii.common.ai.conversation_store import ConversationStore
    from schemii.common.metadata.serving import AlreadyServing
    from schemii.services import create_services
    from working_claims import application, claim_settings, restart, stage

    progress = ManagedProgress()
    with progress.resource("settings", claim_settings()) as (env, root, _):
        with stage(timings, "registration"), progress.resource("application", application(origin, env)) as (admin, _, _):
            files = persistent_files(api, admin, root, progress)
            assert files
            stale = admin.app.state.services.metadata.serving
            actor = next(iter(files.values()))[-1]
            admin.app.state.schemoo_ai.store.create(actor, dict(
                id="startup-proof", status="working", revision=1, modelId="probe",
                messages=[], activity=[], updatedAt=datetime.now(timezone.utc).isoformat()))
            with progress.step("competing-start"):
                try:
                    with application(origin, env):
                        raise AssertionError("second server accepted")
                except AlreadyServing:
                    pass
                assert api(admin, "GET", "/readiness")["ready"]
        # A delayed callback cannot borrow a new session after its owner left.
        with progress.step("stale-recovery"), patch.dict(os.environ, env), closing(create_services()) as helper:
            factory = helper.metadata.connection_factory
            store = ConversationStore(factory, helper.admin_config.ai, "schemoo")
            try:
                factory.recover(stale, lambda: store.prune(True))
            except RuntimeError as error:
                assert str(error) == "No serving owner for recovery"
            else:
                raise AssertionError("stale callback received a new database session")
            assert store.get(actor, "startup-proof")["status"] == "working"
        progress.stage = "restart"
        with progress.step("workers"):
            restart(timings, _restarted, api, origin, env, root, files, progress)


if __name__ == "__main__":
    # The launcher gives this short-lived process only the empty staging directory to write.
    assert not any(ROOT.iterdir())
    assert sys.argv[1:] in ([], ["--metrics"])
    statements = SEED + METRIC_SEED if sys.argv[1:] else SEED
    for fixture in FIXTURES:
        if fixture.seed:
            fixture.seed(ROOT / fixture.engine, statements)
    print(";\n".join(statements) + ";")
