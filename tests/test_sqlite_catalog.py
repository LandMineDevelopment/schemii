"""Inspect real, private SnapshotRegistry fixtures only through the managed reader."""

from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
from time import monotonic
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from schemii.common.sqlite import reader
from schemii.common.sqlite.catalog import SQLiteCatalog
from schemii.common.sqlite.reader import ReadCancellation, SnapshotReader
from schemii.common.sqlite.snapshots import SnapshotRegistry
from tests.test_sqlite_reader import _ID, _binding, _fails


_MIXED = """
CREATE TABLE "親.""Parent" (
    "A col" TEXT NOT NULL COLLATE NOCASE,
    "B.列" INTEGER, note BLOB, PRIMARY KEY ("B.列", "A col")
) WITHOUT ROWID, STRICT;
CREATE TABLE "kid's.table" (
    n, "quo""te" VARCHAR(20) DEFAULT ('don''t  fold' || '  '),
    a integer, b text,
    x NUMERIC(11, 2) CHECK (x IS NULL OR x > 0),
    v TEXT GENERATED ALWAYS AS (lower(b)) VIRTUAL,
    s REAL AS (a * 1.00) STORED,
    UNIQUE(a,b),
    FOREIGN KEY(a, b) REFERENCES "親.""Parent" ON DELETE CASCADE ON UPDATE SET NULL,
    FOREIGN KEY(b, a) REFERENCES "親.""parent"("a col", "B.列") DEFERRABLE INITIALLY DEFERRED
);
INSERT INTO "kid's.table"(n) VALUES(7),('007'),(x'1200'),(NULL);
CREATE UNIQUE INDEX "idx'""危.險" ON "kid's.table" (lower(b) DESC, a COLLATE NOCASE)
    WHERE b <> ' WHERE ' AND a IS NOT NULL;
CREATE VIEW "over.view" AS SELECT b, n, v, a+1 AS calc FROM "kid's.table";
CREATE TRIGGER "kid's.table" AFTER UPDATE ON "kid's.table" BEGIN
    SELECT raise(ABORT, 'never execute this;  keep  spaces');
END;
CREATE TABLE loose(id TEXT PRIMARY KEY, point "FLOATING POINT", balance DOUBLE, payload ANY);
CREATE TABLE typed(id INTEGER PRIMARY KEY, payload ANY) STRICT;
CREATE TABLE no_keys("rowid", "_rowid_", "oid");
"""


@pytest.fixture
def publish(tmp_path):
    roots: list[Path] = []

    def create(sql, generation=1):
        root = tmp_path / f"fixture {len(roots)}"
        root.mkdir()
        roots.append(root)
        path = root / f"{_ID}.{generation}.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(sql)
            db.commit()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest = root / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "version": 1,
                    "snapshots": [
                        {
                            "snapshot_id": _ID,
                            "generation": generation,
                            "label": "Catalog",
                            "refreshed_at": "2026-12-13T00:00:00Z",
                            "sha256": digest,
                        }
                    ],
                }
            )
        )
        path.chmod(0o440)
        manifest.chmod(0o440)
        root.chmod(0o550)
        return SnapshotReader(SnapshotRegistry(root)), digest

    yield create
    for root in roots:
        root.chmod(0o700)
    assert not reader._actors and not reader._resources


def _inspect(published, check=_binding):
    worker, digest = published
    return worker.inspect_catalog(check, expected_sha256=digest)


def _objects(catalog):
    return {(obj.kind, obj.name): obj for obj in catalog.objects}


def test_native_schema_and_keys_preserve_exact_source_and_order(publish):
    store = publish(_MIXED)
    catalog = _inspect(store)
    assert catalog.identity == _binding().identity
    assert catalog.namespace == "main"
    assert all(obj.protected for obj in catalog.objects)
    objects = _objects(catalog)
    assert len(objects) == len(catalog.objects)
    assert list(objects)[:2] == [("table", '親."Parent'), ("table", "kid's.table")]
    parent = objects["table", '親."Parent']
    assert parent.strict and parent.without_rowid
    assert parent.primary_key == ("B.列", "A col")
    assert parent.indexes == ('sqlite_autoindex_親."Parent_1',)
    pk = objects["index", parent.indexes[0]]
    assert pk.sql is None and pk.index.origin == "pk"
    assert [t.name for t in pk.index.terms if t.key] == ["B.列", "A col"]
    assert [t.name for t in pk.index.terms if not t.key] == ["note"]
    child = objects["table", "kid's.table"]
    assert child.primary_key == ()
    assert child.strict is child.without_rowid is False
    assert [c.cid for c in child.columns] == list(range(7))
    assert [c.name for c in child.columns] == ["n", 'quo"te', "a", "b", "x", "v", "s"]
    assert [c.affinity for c in child.columns] == [
        "BLOB",
        "TEXT",
        "INTEGER",
        "TEXT",
        "NUMERIC",
        "TEXT",
        "REAL",
    ]
    plain, quoted, _, _, decimal, virtual, stored = child.columns
    assert plain.declared_type == "" and plain.default_sql is None
    assert quoted.declared_type == "VARCHAR(20)"
    assert quoted.default_sql == "'don''t  fold' || '  '"
    assert decimal.declared_type == "NUMERIC(11, 2)"
    assert (virtual.hidden, virtual.generated) == (2, "virtual")
    assert (stored.hidden, stored.generated) == (3, "stored")
    assert "CHECK (x IS NULL OR x > 0)" in child.sql
    assert "s REAL AS (a * 1.00) STORED" in child.sql
    assert "generated_expression_in_sql" in child.warnings
    loose = objects["table", "loose"]
    assert loose.primary_key == ("id",) and not loose.columns[0].not_null
    assert [c.affinity for c in loose.columns] == ["TEXT", "INTEGER", "REAL", "NUMERIC"]
    assert objects["table", "typed"].columns[1].affinity == "BLOB"
    empty = objects["table", "no_keys"]
    assert empty.primary_key == empty.indexes == empty.foreign_keys == ()


def test_composite_keys_resolve_only_against_declared_columns(publish):
    catalog = _inspect(publish(_MIXED))
    objects = _objects(catalog)
    child = objects["table", "kid's.table"]
    parent = objects["table", '親."Parent']
    explicit, implicit = child.foreign_keys
    assert (explicit.id, implicit.id) == (0, 1)
    assert explicit.source_columns == ("b", "a")
    assert explicit.target_table == '親."parent'
    assert explicit.target_columns == ("a col", "B.列")
    assert catalog.referenced_columns(explicit) == ("A col", "B.列")
    assert implicit.source_columns == ("a", "b")
    assert implicit.target_columns is None
    assert catalog.referenced_columns(implicit) == parent.primary_key
    assert (implicit.on_update, implicit.on_delete) == ("SET NULL", "CASCADE")
    assert "DEFERRABLE INITIALLY DEFERRED" in child.sql
    assert "unresolved_foreign_key" not in child.warnings
    assert "table_constraints_in_sql" in catalog.warnings


def test_index_terms_and_protected_view_and_trigger_source(publish):
    objects = _objects(_inspect(publish(_MIXED)))
    child = objects["table", "kid's.table"]
    index_name, auto = child.indexes
    assert index_name == """idx'"危.險"""
    index = objects["index", index_name]
    assert index.index.partial and index.index.unique
    assert index.index.origin == "c"
    assert index.sql.endswith("WHERE b <> ' WHERE ' AND a IS NOT NULL")
    assert set(index.warnings) == {
        "index_expression_in_sql",
        "partial_predicate_in_sql",
    }
    expression, ordinary, extra = index.index.terms
    assert expression.cid == -2 and expression.name is None and expression.descending
    assert ordinary.cid == 2 and ordinary.name == "a" and ordinary.collation == "NOCASE"
    assert extra.cid == -1 and not extra.key
    assert objects["index", auto].index.origin == "u"
    assert objects["index", auto].sql is None
    trigger = objects["trigger", "kid's.table"]
    assert trigger.table_name == child.name
    assert "never execute this;  keep  spaces" in trigger.sql
    assert "trigger_dependencies_in_sql" in trigger.warnings
    view = objects["view", "over.view"]
    assert [c.name for c in view.columns] == ["b", "n", "v", "calc"]
    assert all(c.affinity is None for c in view.columns)
    assert view.primary_key is view.indexes is view.foreign_keys is None
    assert "view_dependencies_in_sql" in view.warnings


def test_json_round_trip_protected_source_coverage_and_drift(publish):
    store = publish(_MIXED)
    first = _inspect(store)
    saved = first.model_dump_json()
    assert _inspect(store).model_dump_json() == saved
    # A private metadata store can reorder JSON object keys.
    restored = SQLiteCatalog.model_validate_json(
        json.dumps(json.loads(saved), sort_keys=True)
    )
    assert restored == first
    assert restored.identity.resource.parts == (_ID,)
    assert (
        _objects(restored)["table", "kid's.table"].columns
        == _objects(first)["table", "kid's.table"].columns
    )
    assert store[1] not in saved and "never execute" not in repr(first.objects)
    assert "親" not in repr(restored)
    for field in ("sql", "warnings", "fingerprint"):
        bad = json.loads(saved)
        trigger = next(item for item in bad["objects"] if item["kind"] == "trigger")
        trigger[field] = [] if field == "warnings" else "a" * 64
        with pytest.raises(ValidationError, match="fingerprint mismatch") as caught:
            SQLiteCatalog.model_validate_json(json.dumps(bad))
        assert "never execute" not in str(caught.value)
    bad = json.loads(saved)
    bad["warnings"] = []
    with pytest.raises(ValidationError, match="fingerprint mismatch"):
        SQLiteCatalog.model_validate_json(json.dumps(bad))

    # Whitespace in a protected definition is significant evidence.
    changed = _inspect(publish(_MIXED.replace("keep  spaces", "keep spaces")))
    assert changed.fingerprint != first.fingerprint
    before, after = _objects(first), _objects(changed)
    assert {k for k in before if before[k].fingerprint != after[k].fingerprint} == {
        ("trigger", "kid's.table")
    }
    other = _inspect(store, lambda: _binding(profile="another"))
    assert other.identity != first.identity and other.fingerprint == first.fingerprint
    old = _binding()
    replacement = replace(
        old,
        identity=replace(
            old.identity,
            revision=2,
            resource=replace(old.identity.resource, generation=2),
        ),
    )
    refreshed = publish(_MIXED.replace("('007')", "('008')"), generation=2)
    newer = _inspect(refreshed, lambda: replacement)
    assert newer.identity == replacement.identity
    assert newer.fingerprint == first.fingerprint and refreshed[1] != store[1]
    with _fails("snapshot_stale"):
        _inspect(refreshed)


def test_empty_unresolved_and_native_names_are_distinct(publish):
    empty = _inspect(publish("PRAGMA user_version=1;"))
    assert empty.objects == empty.warnings == ()
    mixed = _inspect(
        publish("""
        CREATE TABLE "" ("" TEXT);
        CREATE TABLE "a'); SELECT untrusted(); --" ("b.列" INTEGER PRIMARY KEY AUTOINCREMENT);
        CREATE TABLE "Ä"(x, y, PRIMARY KEY (x, y));
        CREATE TABLE plain(x);
        CREATE TABLE child(
          a REFERENCES plain, b REFERENCES missing(id), c REFERENCES "Ä",
          d REFERENCES "ä"(x), e REFERENCES plain(unknown)
        );
        CREATE VIEW absent AS SELECT * FROM missing;
        CREATE VIEW blocked AS SELECT load_extension('untrusted');
        CREATE VIEW recursive AS SELECT * FROM recursive;
    """)
    )
    objects = _objects(mixed)
    assert objects["table", ""].columns[0].name == ""
    assert objects["table", "a'); SELECT untrusted(); --"].primary_key == ("b.列",)
    assert "internal_table" in objects["table", "sqlite_sequence"].warnings
    child = objects["table", "child"]
    assert len(child.foreign_keys) == 5
    assert all(mixed.referenced_columns(fk) is None for fk in child.foreign_keys)
    assert "unresolved_foreign_key" in child.warnings
    for view in ("absent", "blocked", "recursive"):
        item = objects["view", view]
        assert item.sql and item.columns is None
        assert "view_columns_unavailable" in item.warnings


@pytest.mark.parametrize(
    ("schema", "definitions"),
    [
        (
            "CREATE TABLE other(label TEXT);"
            "CREATE VIEW ambiguous AS SELECT id FROM base JOIN other;"
            "ALTER TABLE other ADD COLUMN id INTEGER;",
            {"ambiguous": "CREATE VIEW ambiguous AS SELECT id FROM base JOIN other"},
        ),
        (
            "CREATE TABLE other(id INTEGER);"
            "CREATE VIEW joined AS SELECT * FROM base JOIN other USING(id);"
            "DROP TABLE other;"
            "CREATE TABLE other(label TEXT);",
            {"joined": "CREATE VIEW joined AS SELECT * FROM base JOIN other USING(id)"},
        ),
        (
            'CREATE VIEW "A.loop" AS SELECT * FROM cycle;'
            'CREATE VIEW cycle AS SELECT * FROM "A.loop";'
            'CREATE VIEW outer_view AS SELECT * FROM "A.loop";',
            {
                "A.loop": 'CREATE VIEW "A.loop" AS SELECT * FROM cycle',
                "cycle": 'CREATE VIEW cycle AS SELECT * FROM "A.loop"',
                "outer_view": 'CREATE VIEW outer_view AS SELECT * FROM "A.loop"',
            },
        ),
    ],
    ids=["ambiguous-after-alter", "missing-using-column", "nested-cycle"],
)
def test_unresolvable_views_preserve_source_and_other_objects(
    publish, schema, definitions
):
    store = publish(
        "CREATE TABLE base(id INTEGER PRIMARY KEY);"
        + schema
        + "CREATE VIEW intact AS SELECT id FROM base;"
    )
    catalog = _inspect(store)
    objects = _objects(catalog)
    assert objects["table", "base"].primary_key == ("id",)
    assert [col.name for col in objects["view", "intact"].columns] == ["id"]
    assert "view_columns_unavailable" not in objects["view", "intact"].warnings
    for name, sql in definitions.items():
        item = objects["view", name]
        assert item.protected and item.sql == sql and item.columns is None
        assert item.warnings == ("view_dependencies_in_sql", "view_columns_unavailable")
    assert "view_columns_unavailable" in catalog.warnings
    restored = SQLiteCatalog.model_validate_json(catalog.model_dump_json())
    assert restored == catalog == _inspect(store)


def _observe(monkeypatch, before=None):
    connect = sqlite3.connect
    trace: list[str] = []
    closed = []

    class Observed(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if before and sql.startswith("PRAGMA main.") and "(" in sql:
                sql = before(sql)
            return super().execute(sql, parameters)

        def close(self):
            closed.append(self.in_transaction)
            super().close()

    def instrument(*args, **kwargs):
        db = connect(*args, **kwargs, factory=Observed)
        db.set_trace_callback(trace.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", instrument)
    return trace, closed


def test_no_virtual_module_connection_even_through_view_or_table_list(
    publish, monkeypatch
):
    store = publish("""
        CREATE VIRTUAL TABLE docs USING fts5(body);
        CREATE VIEW indirect AS SELECT * FROM docs;
        CREATE TABLE ordinary (id INTEGER PRIMARY KEY, payload ANY) STRICT;
    """)
    trace, closed = _observe(monkeypatch)
    catalog = _inspect(store)
    items = _objects(catalog)
    virtual = items["table", "docs"]
    assert virtual.virtual and "USING fts5(body)" in virtual.sql
    assert virtual.columns is virtual.indexes is virtual.foreign_keys is None
    assert "virtual_table_uninspected" in virtual.warnings
    assert "possible_shadow_table" in items["table", "docs_content"].warnings
    assert items["view", "indirect"].columns is None
    table = items["table", "ordinary"]
    assert table.primary_key == ("id",)
    assert table.strict is table.columns[1].affinity is None
    assert "table_flags_unavailable" in table.warnings
    assert "table_list" not in " ".join(trace)
    assert not any("('docs')" in sql or "('indirect')" in sql for sql in trace)
    selects = [sql for sql in trace if "SELECT" in sql.upper()]
    assert len(selects) == 1 and "FROM main.sqlite_schema" in selects[0]
    assert trace.count("BEGIN") == 1 and closed == [True]


def test_single_pinned_operation_and_no_row_or_definition_execution(
    publish, monkeypatch
):
    store = publish(_MIXED)
    trace, closed = _observe(monkeypatch)
    _inspect(store)
    assert trace.count("BEGIN") == 1 and closed == [True]
    assert [sql for sql in trace if sql.startswith("SELECT")] == [
        "SELECT type, name, tbl_name, sql, rootpage FROM main.sqlite_schema ORDER BY rowid"
    ]
    assert "PRAGMA main.table_xinfo('kid''s.table')" in trace
    assert not any("never execute" in sql or " WHERE " in sql for sql in trace)


@pytest.mark.parametrize("stage", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("change", ["revoked", "revision"])
def test_recheck_before_access_and_delivery(publish, stage, change):
    store = publish("CREATE TABLE priv(x);")
    selected = _binding()
    calls = 0

    def grant():
        nonlocal calls
        calls += 1
        if calls == stage:
            if change == "revoked":
                raise PermissionError("private grant")
            return replace(selected, identity=replace(selected.identity, revision=5))
        return selected

    with _fails("snapshot_denied" if change == "revoked" else "snapshot_stale"):
        _inspect(store, grant)
    assert calls == (2 if stage == 1 and change == "revision" else stage)
    assert _inspect(store).identity == selected.identity


@pytest.mark.parametrize("fault", ["cancel", "timeout", "shape", "missing"])
def test_discard_incomplete_inspection_and_release(publish, monkeypatch, fault):
    worker, digest = publish(_MIXED)
    cancel = ReadCancellation()
    now = monotonic()

    def before(sql):
        nonlocal now
        if "index_list(" in sql:
            if fault == "cancel":
                cancel.cancel()
            if fault == "timeout":
                now += 3
            if fault == "shape":
                return "PRAGMA main.table_xinfo('wrong')"
            if fault == "missing":
                # Emulate a build where a PRAGMA is silently ignored.
                return "-- no result set"
        return sql

    with monkeypatch.context() as patch:
        patch.setattr(reader, "monotonic", lambda: now)
        trace, closed = _observe(patch, before)
        with _fails(
            {"cancel": "snapshot_cancelled", "timeout": "snapshot_timeout"}.get(
                fault, "sqlite_unavailable"
            )
        ):
            worker.inspect_catalog(_binding, expected_sha256=digest, cancel=cancel)
        assert any("table_xinfo" in sql for sql in trace)
        assert closed == [True]
        assert cancel._connection is None
        assert not reader._actors and not reader._resources
    assert worker.probe(_binding, expected_sha256=digest)


@pytest.mark.parametrize(
    ("limit", "value"), [("_MAX_ROWS", 25), ("_MAX_BYTES", 6000), ("_MAX_STEPS", 300)]
)
def test_limits_apply_to_the_complete_operation(publish, monkeypatch, limit, value):
    store = publish(_MIXED)
    with monkeypatch.context() as patch:
        patch.setattr(reader, limit, value)
        with _fails("snapshot_limit"):
            _inspect(store)
    assert _inspect(store).objects


def test_oversized_quoted_metadata_argument_cannot_be_truncated(publish):
    # Quoting an apostrophe doubles its length inside the PRAGMA argument.
    identifier = "'" * 4096
    store = publish(f'CREATE TABLE "{identifier}" (x)')
    with _fails("snapshot_limit"):
        _inspect(store)
    assert store[0].probe(_binding, expected_sha256=store[1])


def test_unavailable_engine_and_oversized_view_fail_closed(publish, monkeypatch):
    store = publish("CREATE TABLE ordinary(x);")
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "sqlite_version_info", (3, 36, 0))
        with _fails("sqlite_unavailable"):
            _inspect(store)
        assert store[0].probe(_binding, expected_sha256=store[1])
    wide = publish(
        "CREATE VIEW wide AS SELECT " + ",".join(f"{i} AS c{i}" for i in range(65))
    )
    with _fails("snapshot_denied"):
        _inspect(wide)


def test_absolute_deadline_and_cancellation_reach_registry_and_delivery(
    publish, monkeypatch
):
    worker, digest = publish(_MIXED)
    registry = worker._registry
    start = monotonic()
    stop = ReadCancellation()
    for deadline in (start, float("nan"), float("inf")):
        with _fails("snapshot_timeout"):
            worker.inspect_catalog(
                lambda: pytest.fail("already expired"),
                expected_sha256=digest,
                deadline=deadline,
            )

    # Record forwarding while the real registry performs every check.
    opened = Mock(wraps=registry.open_readonly)
    verified = Mock(wraps=registry._checked)
    delivered = Mock(wraps=registry.fingerprint)
    monkeypatch.setattr(registry, "open_readonly", opened)
    monkeypatch.setattr(registry, "_checked", verified)
    monkeypatch.setattr(registry, "fingerprint", delivered)
    deadline = start + 5.0
    assert worker.inspect_catalog(
        _binding, expected_sha256=digest, cancel=stop, deadline=deadline
    ).objects
    check = opened.call_args.kwargs["check"]
    for method in (opened, delivered):
        assert method.call_args.kwargs["deadline"] == deadline
        assert method.call_args.kwargs["check"] is check
    # Before open, pinned transaction, context exit, final digest.
    assert verified.call_count == 4
    for call in verified.call_args_list:
        budget = call.args[2]
        assert budget.deadline == deadline
        assert budget.check is check
    stop.cancel()
    with _fails("snapshot_cancelled"):
        check()
