"""Validate native DDL against an independently constructed, empty schema."""

from contextlib import closing
import sqlite3

import pytest

from schemii.common.backends import TargetIdentity, TargetResource
from schemii.common.sqlite.catalog import _inspect
from schemii.common.sqlite.reader import ReadResult
from schemii.schemii.designs.sqlite_definitions import (
    SQLiteDefinition,
    SQLiteDesignError,
    SQLiteEdit,
    SQLiteValidator,
)
from schemii.schemii.designs.sqlite_document import (
    edit_sqlite_document,
    sqlite_document_from_catalog,
)
from schemii.schemii.designs.sqlite_export import export_sqlite_sql
from schemii.schemii.designs.sqlite_validation import validate_sqlite_definitions

_validate: SQLiteValidator = validate_sqlite_definitions


def _item(sql, name="t", kind="table", ordinal=0, owner=None):
    return SQLiteDefinition(
        ordinal=ordinal,
        kind=kind,
        name=name,
        table_name=name if owner is None else owner,
        sql=sql,
    )


_TABLE = _item("CREATE TABLE t(id INTEGER PRIMARY KEY, label TEXT)")
_MIXED = (
    """CREATE TABLE "親.""A" (
        k TEXT COLLATE NOCASE, n INTEGER, PRIMARY KEY(n,k)
    ) WITHOUT ROWID, STRICT""",
    """CREATE TABLE "child's.table" (
        id INTEGER PRIMARY KEY AUTOINCREMENT, v, "a""b" VARCHAR(20) DEFAULT ('a;''b'),
        n INTEGER CHECK (n > 0), k TEXT,
        norm TEXT AS (lower(k)) VIRTUAL, doubled INTEGER AS (n*2) STORED,
        UNIQUE(n,k),
        FOREIGN KEY(n,k) REFERENCES "親.""a" ON UPDATE CASCADE,
        FOREIGN KEY(k,n) REFERENCES "親.""A"(k,n) DEFERRABLE INITIALLY DEFERRED
    )""",
    """CREATE UNIQUE INDEX "quote;""ix" ON "child's.table"
       (lower(k) DESC, n COLLATE BINARY) WHERE k <> 'a;b' AND n IS NOT NULL""",
    'CREATE TABLE [audit] (id INTEGER, "key" TEXT, logged TEXT DEFAULT CURRENT_TIMESTAMP)',
    """CREATE VIEW "view.x" AS SELECT id, norm, doubled FROM "child's.table" """,
    """CREATE TRIGGER "child's.table" AFTER UPDATE OF "a""b", [k] ON "child's.table"
        WHEN old.k <> new.k BEGIN
        -- Body semicolons and comments are source.
        INSERT INTO audit(id,"key") VALUES(new.id, new.k);
        SELECT CASE WHEN new.k='' THEN raise(ABORT, 'no; empty') END;
    END""",
    """CREATE TRIGGER `archive` INSTEAD OF DELETE ON "view.x" BEGIN
        DELETE FROM "child's.table" WHERE id=old.id;
    END""",
    "CREATE TABLE unrelated(id, typed NUMERIC(9, 2))",
)


def _reference(statements):
    identity = TargetIdentity(
        TargetResource("sqlite", ("fixture",), 1), None, "p", 1, "read_only"
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        if isinstance(statements, str):
            db.executescript(statements)
        else:
            for statement in statements:
                db.execute(statement)

        def query(sql, parameters):
            with closing(db.execute(sql, parameters)) as cursor:
                return ReadResult(
                    tuple(col[0] for col in cursor.description), tuple(cursor)
                )

        return _inspect(identity, query)


def test_native_reinspection_preserves_unrelated_source_and_automatic_objects():
    original = _reference(_MIXED)
    edit = "CREATE TABLE unrelated(id, typed NUMERIC(9, 2), note TEXT)"
    expected = _reference((*_MIXED[:-1], edit))
    definitions = tuple(
        _item(
            (edit if obj.name == "unrelated" else obj.sql) + ";\n",
            obj.name,
            obj.kind,
            i,
            obj.table_name,
        )
        for i, obj in enumerate(original.objects)
        if obj.sql is not None and obj.name != "sqlite_sequence"
    )
    actual = _validate(definitions)
    assert actual.identity != original.identity
    assert actual.identity.resource.parts == (":memory:",)
    assert actual.objects == expected.objects
    assert actual.fingerprint == expected.fingerprint
    assert actual.warnings == expected.warnings
    before = {(o.kind, o.name): o for o in original.objects}
    for obj in actual.objects:
        if obj.name != "unrelated":
            assert obj == before[obj.kind, obj.name]
    assert any(obj.sql is None for obj in actual.objects)
    assert any(obj.name == "sqlite_sequence" for obj in actual.objects)
    assert _validate(definitions) == actual


def test_unrelated_edit_and_export_preserve_empty_names_and_literal_values():
    statements = (
        """CREATE TABLE "" (
            "" INT PRIMARY KEY,
            label TEXT DEFAULT 'sqlite_data',
            info TEXT DEFAULT ('pragma_table_info'),
            payload TEXT DEFAULT (coalesce(NULL, 'json_each')),
            tag TEXT AS ('sqlite_tag' || label)
        )""",
        """CREATE INDEX ix ON ""("") WHERE label IN ('sqlite_data', 'json_each')""",
        """CREATE TRIGGER tr AFTER UPDATE OF "" ON ""
            BEGIN SELECT NEW."", 'pragma_table_info'; END""",
        '''CREATE VIEW v AS SELECT DISTINCT 'sqlite_data', label FROM ""''',
    )
    original = _reference((*statements, "CREATE TABLE unrelated(id)"))
    document = sqlite_document_from_catalog(original)
    change = SQLiteEdit(
        kind="table", name="unrelated", sql="CREATE TABLE unrelated(id, extra)"
    )
    edited = edit_sqlite_document(document, (change,), validate=_validate)
    assert edited.objects[:-1] == original.objects[:-1]
    script = export_sqlite_sql(edited, validate=_validate)
    assert script == "".join(sql + ";\n" for sql in (*statements, change.sql))
    assert sqlite_document_from_catalog(_reference(script)) == edited


@pytest.mark.parametrize(
    "kind, sql",
    [
        ("index", 'CREATE INDEX obj ON ""(x)'),
        ("trigger", 'CREATE TRIGGER obj AFTER INSERT ON "" BEGIN SELECT 1; END'),
    ],
)
def test_empty_owner_is_distinct_from_the_declared_object_name(kind, sql):
    table = _item('CREATE TABLE ""(x)', "")
    definition = _item(sql, "obj", kind, 1, "")
    assert _validate((table, definition)).objects[-1].table_name == ""
    with pytest.raises(SQLiteDesignError, match="definition_identity") as caught:
        _validate((table, definition.model_copy(update={"table_name": "obj"})))
    assert caught.value.ordinal == 1


def test_view_literals_that_match_other_view_names_are_not_dependencies():
    items = (
        _item("CREATE VIEW a AS SELECT 'b' AS label", "a", "view"),
        _item("CREATE VIEW b AS SELECT 'a' AS label", "b", "view", 1),
    )
    assert (
        _validate(items).objects
        == _reference(tuple(item.sql for item in items)).objects
    )


@pytest.mark.parametrize(
    "tail", ["", "   ;\n", "  -- keep this;\n;\n", " /* end */ ;\n"]
)
def test_sql_is_submitted_exactly_as_provided_including_export_terminator(tail):
    sql = "CREATE INDEX ix ON t(label)" + tail
    result = _validate((_TABLE, _item(sql, "ix", "index", 1, "t")))
    assert result.objects == _reference((_TABLE.sql, sql)).objects


@pytest.mark.parametrize("tail", [" /*draft", " /*/", " /*open;\n;\n"])
def test_open_block_comment_cannot_swallow_a_later_exported_definition(tail):
    sql = "CREATE INDEX ix ON t(label)" + tail
    with pytest.raises(SQLiteDesignError, match="invalid_definition"):
        _validate((_TABLE, _item(sql, "ix", "index", 1, "t")))


def test_comments_and_quoted_punctuation_are_not_statement_boundaries():
    sql = """CREATE /* event */ TRIGGER "tr"";" BEFORE UPDATE OF /* ON */ label
        ON t BEGIN SELECT '/*', 'newline; --', new.label; END;"""
    result = _validate((_TABLE, _item(sql, 'tr";', "trigger", 1, "t")))
    assert result.objects == _reference((_TABLE.sql, sql)).objects


def test_main_qualification_and_forward_references_use_native_normalization():
    result = _validate(
        (
            _item('CREATE VIEW main."later" AS SELECT * FROM "next"', "later", "view"),
            _item(
                'CREATE VIEW "next" AS SELECT count(*) AS n FROM m', "next", "view", 1
            ),
            _item("create table [main].m (v REFERENCES p)", "m", ordinal=2),
            _item("CREATE TABLE p(id INTEGER PRIMARY KEY)", "p", ordinal=3),
        )
    )
    assert result.objects[0].sql == 'CREATE VIEW "later" AS SELECT * FROM "next"'
    assert result.objects[0].columns[0].name == "n"
    assert result.objects[2].sql == "CREATE TABLE m (v REFERENCES p)"
    assert _validate(()).objects == ()


@pytest.mark.parametrize(
    "definition",
    [
        _item("CREATE TABLE T(id)"),
        _item("CREATE TABLE t(x)", owner="other"),
        _item("CREATE VIEW t AS SELECT 1"),
        _item('CREATE TABLE "main.t"(x)'),
        _item("CREATE TABLE temp.t(x)"),
        _item("CREATE TEMPORARY TABLE t(x)"),
        _item("CREATE VIRTUAL TABLE t USING fts5(label)"),
        _item("CREATE TABLE IF NOT EXISTS t(x)"),
        _item("EXPLAIN CREATE TABLE t(x)"),
        _item("CREATE TABLE t AS SELECT 1"),
        _item("CREATE TABLE t /* comment */ AS VALUES ('user data')"),
        _item("CREATE TABLE t AS WITH src AS (SELECT 1) SELECT * FROM src"),
        _item("CREATE TABLE t(x DEFAULT (zeroblob(64)))"),
        _item("CREATE TABLE t(x DEFAULT (unknown_function()))"),
        _item("CREATE TABLE t(x CHECK(load_extension('missing')))"),
        _item("CREATE TABLE t(x COLLATE unknown)"),
        _item("CREATE TABLE t(x, y AS (y))"),
        _item("CREATE TABLE t(x); CREATE TABLE x(y)"),
        _item("CREATE TABLE t(x); -- separator\n INSERT INTO t VALUES (1)"),
        _item("CREATE TABLE t(x); PRAGMA user_version=1"),
        _item("CREATE TABLE t(x)\0; SELECT 1"),
        _item("CREATE TABLE sqlite_sequence(name,seq)", "sqlite_sequence"),
        _item("ATTACH ':memory:' AS aux"),
        _item("PRAGMA writable_schema=ON"),
        _item("BEGIN"),
        _item("VACUUM"),
        _item("SELECT 1"),
        _item(""),
    ],
)
def test_rejects_non_equivalent_or_unsafe_creation(definition):
    with pytest.raises(SQLiteDesignError):
        _validate((definition,))


@pytest.mark.parametrize(
    "body",
    [
        "AFTER INSERT ON t BEGIN SELECT new.unknown; END",
        "AFTER UPDATE OF label, nope ON t BEGIN SELECT 1; END",
        "AFTER UPDATE OF missing ON t BEGIN SELECT 1; END",
        "AFTER UPDATE ON t WHEN 0 BEGIN SELECT old.missing; END",
        "AFTER DELETE ON t BEGIN UPDATE nowhere SET label=old.label; END",
        "AFTER DELETE ON t BEGIN SELECT load_extension('missing'); END",
        "AFTER INSERT ON t BEGIN SELECT * FROM pragma_database_list; END",
        "AFTER INSERT ON t BEGIN SELECT 1; END; DELETE FROM t",
        "AFTER INSERT ON t BEGIN SELECT 1; END; CREATE VIEW v AS SELECT 1",
    ],
)
def test_native_trigger_programs_are_checked_without_firing(body):
    definition = _item("CREATE TRIGGER tr " + body, "tr", "trigger", 4, "t")
    with pytest.raises(SQLiteDesignError) as caught:
        _validate((_TABLE, definition))
    assert caught.value.ordinal == 4


def test_shared_trigger_event_does_not_blame_the_first_definition():
    good = _item(
        "CREATE TRIGGER a AFTER INSERT ON t BEGIN SELECT 1; END", "a", "trigger", 1, "t"
    )
    bad = _item(
        "CREATE TRIGGER b AFTER INSERT ON t BEGIN SELECT new.absent; END",
        "b",
        "trigger",
        2,
        "t",
    )
    with pytest.raises(SQLiteDesignError, match="unresolved_dependency") as caught:
        _validate((_TABLE, good, bad))
    assert caught.value.ordinal is None


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM absent",
        'SELECT "missing" FROM t',
        "SELECT t.id FROM t JOIN t",
        "SELECT * FROM v",
        "SELECT * FROM sqlite_schema",
        "SELECT * FROM main.'pragma_table_info'('t')",
        "SELECT * FROM json_each('[1]')",
        "SELECT * FROM dbstat",
        "SELECT randomblob(1000)",
        "SELECT load_extension('missing')",
        "SELECT unknown(label) FROM t",
        "SELECT id COLLATE unknown FROM t",
        "WITH unused AS (SELECT * FROM absent) SELECT 1",
    ],
)
def test_view_resolution_is_required(query):
    with pytest.raises(SQLiteDesignError):
        _validate((_TABLE, _item("CREATE VIEW v AS " + query, "v", "view", 1)))


@pytest.mark.parametrize("target", ["missing", "t(missing)", "t(label)", "t(id,label)"])
def test_foreign_keys_require_a_resolved_compatible_parent_key(target):
    with pytest.raises(SQLiteDesignError):
        _validate(
            (
                _TABLE,
                _item(
                    "CREATE TABLE child(v REFERENCES " + target + ")",
                    "child",
                    ordinal=1,
                ),
            )
        )


def test_order_identity_and_owner_are_checked_independently_of_sql():
    other = _item("CREATE TABLE other(i)", "other", ordinal=1)
    for items in (
        (other, _TABLE),
        (_TABLE, other.model_copy(update={"ordinal": 0})),
        (_TABLE, _item("CREATE INDEX ix ON t(label)", "ix", "index", 1, "other")),
        (
            _TABLE,
            _item(
                "CREATE TRIGGER tr AFTER INSERT ON t BEGIN SELECT 1; END",
                "tr",
                "trigger",
                1,
                "other",
            ),
        ),
        (_TABLE, _item("CREATE INDEX ix ON t(missing)", "ix", "index", 1, "t")),
        (_TABLE, _item("CREATE INDEX ix ON t(label)", "ix", "trigger", 1, "t")),
    ):
        with pytest.raises(SQLiteDesignError):
            _validate(items)
