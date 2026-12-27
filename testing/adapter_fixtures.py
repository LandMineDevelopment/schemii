"""Launcher-owned inputs and independent expectations for the public adapter cases."""

import json
import os
import subprocess
import sys
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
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


def seed_snapshot(path):
    # Each CLI invocation executes one complete statement and fails on a SQL error.
    for statement in SEED:
        subprocess.run([sys.executable, "-m", "sqlite3", path, statement], check=True, stdout=subprocess.DEVNULL)


def snapshot_reference(api, admin, path):
    manifest = json.loads(Path("/run/schemii/snapshots/manifest.json").read_bytes())
    source, = (s for s in manifest["snapshots"] if s["label"] == "Notes")
    assert source["sha256"] == sha256(path.read_bytes()).hexdigest()
    available = api(admin, "GET", SNAPSHOTS + "/available")["snapshots"]
    item, = (s for s in available if s["label"] == "Notes")
    assert item["snapshotId"] == source["snapshot_id"] and item["generation"] == source["generation"] == 1
    return dict(snapshotId=item["snapshotId"], generation=item["generation"])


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
    seed: Callable | None = None
    reference: Callable | None = None


FIXTURES = (
    Fixture("postgresql", "public", SERVER, SERVER, 4, add_column, json_plan,
            analyze=True, list_aggregate=True, cast_instants=True, counted_pages=False),
    Fixture("sqlite", "main", SNAPSHOT, WORKING, 2, replace_table, detail_plan,
            analyze=False, list_aggregate=False, cast_instants=False, counted_pages=True,
            seed=seed_snapshot, reference=snapshot_reference),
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


def access(*profiles, managed, writer=None):
    grants = [dict(owner_id=p["ownerId"], connection_id=p["id"], allow_authoring=True,
                   allow_analytics=managed, allow_ai=managed, allow_row_updates=p is writer,
                   **(FILE_GRANTS if p is writer else {})) for p in profiles]
    return dict(direct_access=dict(capabilities=CAPS, connections=grants))


def setup_admin(api, admin, root):
    body = dict(**root, display_name="Admin", setup_token=os.environ["SCHEMII_SETUP_TOKEN"])
    assert api(admin, "POST", "/auth/setup", body)["is_admin"]


class ManagedProgress:
    """Pass only the progress cursor and monotonic origin to the restarted worker."""

    STEPS = frozenset("""
        settings-open settings-close application-open application-close admin-setup admin-login
        worker-spawn worker-stop provider register-profiles grant-reader clients-open clients-close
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
        print(json.dumps(event), file=sys.stderr, flush=True)

    @contextmanager
    def step(self, name):
        self.emit(name)
        yield
        self.emit(name, complete=True)

    @contextmanager
    def provider(self, engine):
        if engine not in {f.engine for f in FIXTURES if f.seed}:
            raise ValueError("Unknown managed engine")
        self.engine, self.provider_started = engine, monotonic()
        try:
            with self.step("provider"):
                yield self.step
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


if __name__ == "__main__":
    # The launcher gives this short-lived process only the empty staging directory to write.
    assert not any(ROOT.iterdir())
    for fixture in FIXTURES:
        if fixture.seed:
            fixture.seed(ROOT / fixture.engine)
    print(";\n".join(SEED) + ";")
