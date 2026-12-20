"""Check dependency meaning across native, independently inspected schemas."""

from contextlib import closing
import sqlite3

import pytest

from schemii.common.sqlite.catalog import SQLiteCatalog, SQLiteObject
from schemii.schemii.designs.sqlite_definitions import SQLiteDesignError, SQLiteEdit
from schemii.schemii.designs.sqlite_document import (
    edit_sqlite_document,
    sqlite_document_from_catalog,
)
from schemii.schemii.designs.sqlite_export import export_sqlite_sql
from schemii.schemii.designs.sqlite_validation import validate_sqlite_definitions
from tests.test_sqlite_design_validation import _reference


def _document(*sql):
    return sqlite_document_from_catalog(_reference(sql))


def _edit(document, **tables):
    return edit_sqlite_document(
        document,
        tuple(
            SQLiteEdit(kind="table", name=name, sql=sql) for name, sql in tables.items()
        ),
        validate=validate_sqlite_definitions,
    )


_PARENT = "CREATE TABLE p(a TEXT, b TEXT, PRIMARY KEY(a,b))"
_SWAP = "CREATE TABLE p(a TEXT, b TEXT, PRIMARY KEY(b,a))"
_CHILD = "CREATE TABLE c(x, y, FOREIGN KEY(x,y) REFERENCES p)"

_USERS = "CREATE TABLE users(id TEXT, name TEXT)"
_AUDIT = "CREATE TABLE audit(account_id TEXT, actor TEXT)"
_REORDERED = "CREATE TABLE audit(actor TEXT, account_id TEXT)"
_TRIGGER = "CREATE TRIGGER log AFTER INSERT ON users BEGIN {} END"


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO audit VALUES (new.id, new.name);",
        "INSERT OR IGNORE INTO /* comment */ [AUDIT] VALUES (new.id, new.name);",
        "REPLACE INTO 'audit' SELECT new.id, new.name;",
        'SELECT 1; INSERT INTO "Audit" -- (account_id, actor)\n VALUES (1, 2);',
        "INSERT INTO audit(actor, account_id) VALUES (1, 2); "
        "INSERT INTO `audit` VALUES (3, 4);",
    ],
)
def test_positional_insert_cannot_silently_follow_a_reordered_table(statement):
    original = _document(_USERS, _AUDIT, _TRIGGER.format(statement))
    with pytest.raises(SQLiteDesignError) as caught:
        _edit(original, audit=_REORDERED)
    assert (caught.value.code, caught.value.ordinal) == ("positional_dependency", 2)


def test_require_named_destinations_even_if_the_trigger_has_an_unrelated_edit():
    insert = "INSERT INTO audit VALUES (new.id, new.name);"
    original = _document(_USERS, _AUDIT, _TRIGGER.format(insert))
    reorder = SQLiteEdit(kind="table", name="audit", sql=_REORDERED)

    def change(statement):
        trigger = SQLiteEdit(kind="trigger", name="log", sql=_TRIGGER.format(statement))
        return edit_sqlite_document(
            original, (reorder, trigger), validate=validate_sqlite_definitions
        )

    with pytest.raises(SQLiteDesignError, match="positional_dependency"):
        change("SELECT 42; " + insert)
    explicit = insert.replace("audit", "audit /* names */ (account_id, actor)")
    expected = _document(_USERS, _REORDERED, _TRIGGER.format(explicit))
    assert change(explicit) == expected
    named = _document(_USERS, _AUDIT, _TRIGGER.format(explicit))
    assert _edit(named, audit=_REORDERED) == expected
    script = export_sqlite_sql(expected, validate=validate_sqlite_definitions)
    assert sqlite_document_from_catalog(_reference(script)) == expected


def test_generated_columns_and_unrelated_names_do_not_change_insert_positions():
    insert = _TRIGGER.format(
        "SELECT 'INSERT INTO other VALUES'; INSERT INTO audit VALUES (new.id, new.name);"
    )
    other = "CREATE TABLE other(x, y)"
    swapped = "CREATE TABLE other(y, x)"
    generated = "CREATE TABLE audit(account_id TEXT, tag AS (actor), actor TEXT)"
    assert _edit(
        _document(_USERS, _AUDIT, other, insert), audit=generated, other=swapped
    ) == _document(_USERS, generated, swapped, insert)


@pytest.mark.parametrize(
    "dependent",
    [
        _TRIGGER.format("INSERT INTO audit(account_id, actor) SELECT * FROM users;"),
        "CREATE VIEW v(i, n) AS SELECT u.* FROM users AS u",
        "CREATE VIEW v(i, n) AS SELECT DISTINCT * FROM main.[USERS]",
        "CREATE VIEW v(i, n) AS SELECT u.* FROM audit, users u",
        "CREATE VIEW v(i, n) AS SELECT u.* FROM (audit JOIN users u)",
    ],
)
def test_a_retained_star_cannot_silently_change_its_source_order(dependent):
    original = _document(_USERS, _AUDIT, dependent)
    with pytest.raises(SQLiteDesignError) as caught:
        _edit(original, users="CREATE TABLE users(name TEXT, id TEXT)")
    assert (caught.value.code, caught.value.ordinal) == ("positional_dependency", 2)


def test_star_does_not_match_unrelated_column_names_and_literals():
    records = "CREATE TABLE records(audit TEXT, name TEXT)"
    view = (
        "CREATE VIEW v AS SELECT r.* FROM main.records r "
        "WHERE r.audit IN ('initial', 'audit')"
    )
    original = _document(records, _AUDIT, view)
    assert _edit(original, audit=_REORDERED) == _document(records, _REORDERED, view)


@pytest.mark.parametrize(
    "operator", ["IS DISTINCT FROM", "is not /* same */ distinct from"]
)
@pytest.mark.parametrize(
    ("columns", "query"),
    [
        ("i, n", "SELECT * FROM users WHERE name {} 'audit'"),
        ("i, n, flag", "SELECT *, name {} 'audit' AS flag FROM users"),
        ("i, n, j, m", "SELECT * FROM users u JOIN users v ON u.name {} 'audit'"),
    ],
)
def test_distinct_comparison_does_not_introduce_a_wildcard_source(
    operator, columns, query
):
    if sqlite3.sqlite_version_info < (3, 39):
        pytest.skip("IS DISTINCT FROM requires SQLite 3.39")
    # Fixed output names leave positional shifts invisible in view metadata.
    view = f"CREATE VIEW v({columns}) AS " + query.format(operator)
    original = _document(_USERS, _AUDIT, view)
    assert _edit(original, audit=_REORDERED) == _document(_USERS, _REORDERED, view)
    with pytest.raises(SQLiteDesignError, match="positional_dependency"):
        _edit(original, users="CREATE TABLE users(name TEXT, id TEXT)")


@pytest.mark.parametrize(
    "rhs", ["IN audit", "NOT IN main.AUDIT", "IN /* names */ [Audit]", "IN 'audit'"]
)
def test_table_membership_depends_on_column_order_until_explicitly_projected(rhs):
    view = f"CREATE VIEW v AS SELECT id FROM users WHERE (id, name) {rhs}"
    original = _document(_USERS, _AUDIT, view)
    with pytest.raises(SQLiteDesignError) as caught:
        _edit(original, audit=_REORDERED)
    assert (caught.value.code, caught.value.ordinal) == ("positional_dependency", 2)

    operator = "NOT IN" if rhs.startswith("NOT") else "IN"
    explicit = view.replace(rhs, operator + " (SELECT account_id, actor FROM audit)")
    desired = edit_sqlite_document(
        original,
        (
            SQLiteEdit(kind="table", name="audit", sql=_REORDERED),
            SQLiteEdit(kind="view", name="v", sql=explicit),
        ),
        validate=validate_sqlite_definitions,
    )
    assert desired == _document(_USERS, _REORDERED, explicit)

    def matching_users(script):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(script)
            db.execute("INSERT INTO users VALUES ('42','Lee'),('Lee','42')")
            db.execute("INSERT INTO audit(account_id,actor) VALUES ('42','Lee')")
            return db.execute("SELECT id FROM v").fetchall()

    # All three compile with the same view columns. Only the named projection
    # keeps the original match after the source columns exchange positions.
    expected = matching_users(";".join((_USERS, _AUDIT, view)))
    assert expected == ([("Lee",)] if operator == "NOT IN" else [("42",)])
    assert matching_users(";".join((_USERS, _REORDERED, view))) != expected
    assert (
        matching_users(export_sqlite_sql(desired, validate=validate_sqlite_definitions))
        == expected
    )


def test_trigger_when_membership_is_also_a_positional_source():
    trigger = (
        "CREATE TRIGGER log AFTER INSERT ON users "
        "WHEN (new.id, new.name) NOT IN audit BEGIN "
        "INSERT INTO audit(account_id,actor) VALUES(new.id,new.name); END"
    )
    with pytest.raises(SQLiteDesignError, match="positional_dependency"):
        _edit(_document(_USERS, _AUDIT, trigger), audit=_REORDERED)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT u.* FROM users u WHERE (u.id, u.name) NOT IN "
        "(SELECT account_id, actor FROM audit)",
        "SELECT * FROM (SELECT actor, account_id FROM audit)",
        "SELECT u.* FROM users u UNION ALL SELECT account_id, actor FROM audit",
        "SELECT u.* FROM users AS u JOIN audit AS a ON u.id = a.account_id",
        "SELECT u.* FROM users AS u WHERE u.id IN ('audit', 'other')",
        "SELECT id FROM users WHERE EXISTS(SELECT * FROM users) "
        "AND id IN (SELECT account_id FROM audit)",
    ],
)
def test_wildcards_apply_only_to_their_own_inputs(query):
    view = "CREATE VIEW v AS " + query
    original = _document(_USERS, _AUDIT, view)
    assert _edit(original, audit=_REORDERED) == _document(_USERS, _REORDERED, view)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT id FROM users WHERE (id, name) IN (SELECT * FROM audit)",
        "SELECT (SELECT 1), a.* FROM users u JOIN audit a ON u.id = a.account_id",
        "SELECT * FROM (SELECT * FROM audit)",
        "SELECT id, name FROM users UNION ALL SELECT * FROM audit",
        "SELECT * FROM (audit JOIN users ON account_id = id)",
    ],
)
def test_nested_and_compound_projections_keep_their_own_dependencies(query):
    trigger = _TRIGGER.format(query + ";")
    original = _document(_USERS, _AUDIT, trigger)
    with pytest.raises(SQLiteDesignError) as caught:
        _edit(original, audit=_REORDERED)
    assert (caught.value.code, caught.value.ordinal) == ("positional_dependency", 2)


def test_aggregates_and_named_input_columns_do_not_depend_on_position():
    trigger = _TRIGGER.format(
        "INSERT INTO audit(account_id, actor) SELECT id, name FROM users;"
    )
    view = "CREATE VIEW v AS SELECT count(*) AS n FROM users"
    reordered = "CREATE TABLE users(name TEXT, id TEXT)"
    original = _document(_USERS, _AUDIT, trigger, view)
    assert _edit(original, users=reordered) == _document(
        reordered, _AUDIT, trigger, view
    )


@pytest.mark.parametrize(
    "resubmitted",
    [
        {},
        {"c": _CHILD},
        {"c": "CREATE TABLE c(x, y, note, FOREIGN KEY(x,y) REFERENCES P)"},
    ],
)
def test_implicit_composite_reference_cannot_silently_follow_a_reordered_key(
    resubmitted,
):
    original = _document(_PARENT, _CHILD)
    assert original.objects[2].name == "c"
    assert original.objects[2].foreign_keys[0].target_columns is None
    with pytest.raises(SQLiteDesignError) as caught:
        _edit(original, p=_SWAP, **resubmitted)
    assert (caught.value.code, caught.value.ordinal) == ("unintended_change", 2)


def test_inserted_column_updates_only_the_native_index_positions():
    table = "CREATE TABLE t(id INTEGER PRIMARY KEY, label TEXT)"
    index = "CREATE INDEX ix ON t(label)"
    updated = "CREATE TABLE t(id INTEGER PRIMARY KEY, note, label TEXT)"
    original = _document(table, index)
    edited = _edit(original, t=updated)
    assert original.objects[1].index.terms[0].cid == 1
    assert edited.objects[1].index.terms[0].cid == 2
    assert edited == _document(updated, index)
    assert export_sqlite_sql(edited, validate=validate_sqlite_definitions) == (
        updated + ";\n" + index + ";\n"
    )


@pytest.mark.parametrize("columns", ["(a,b)", "(b,a)"])
def test_deliberately_named_targets_allow_a_parent_key_reorder(columns):
    explicit = _CHILD.replace("REFERENCES p", "REFERENCES P" + columns)
    desired = _edit(_document(_PARENT, _CHILD), p=_SWAP, c=explicit)
    assert desired == _document(_SWAP, explicit)
    assert export_sqlite_sql(desired, validate=validate_sqlite_definitions) == (
        _SWAP + ";\n" + explicit + ";\n"
    )
    assert _edit(_document(_PARENT, explicit), p=_SWAP) == desired


def test_every_affected_child_must_change_its_reference():
    second = "CREATE TABLE d(i, j, FOREIGN KEY(i,j) REFERENCES p)"
    original = _document(_PARENT, _CHILD, second)
    explicit = _CHILD.replace("REFERENCES p", "REFERENCES p(a,b)")
    with pytest.raises(SQLiteDesignError) as caught:
        _edit(original, p=_SWAP, c=explicit)
    assert (caught.value.code, caught.value.ordinal) == ("unintended_change", 3)
    reordered = second.replace("KEY(i,j)", "KEY(j,i)")
    assert _edit(original, p=_SWAP, c=explicit, d=reordered) == _document(
        _SWAP, explicit, reordered
    )


def test_retained_reference_is_compared_across_action_and_foreign_key_id_changes():
    child = "CREATE TABLE c(x, y, FOREIGN KEY(x,y) REFERENCES P ON DELETE CASCADE)"
    updated = (
        "CREATE TABLE c(x, y, FOREIGN KEY(X,Y) REFERENCES p ON DELETE SET NULL, "
        "FOREIGN KEY(y,x) REFERENCES p(b,a))"
    )
    original = _document(_PARENT, child)
    assert _edit(original, c=updated) == _document(_PARENT, updated)
    with pytest.raises(SQLiteDesignError) as caught:
        _edit(original, p=_SWAP, c=updated)
    assert (caught.value.code, caught.value.ordinal) == ("unintended_change", 2)


def test_self_references_require_a_deliberate_relationship_change():
    table = (
        "CREATE TABLE p(a, b, x, y, PRIMARY KEY(a,b), "
        "FOREIGN KEY(x,y) REFERENCES p) WITHOUT ROWID"
    )
    swapped = table.replace("PRIMARY KEY(a,b)", "PRIMARY KEY(b,a)")
    original = _document(table)
    with pytest.raises(SQLiteDesignError) as caught:
        _edit(original, p=swapped)
    assert (caught.value.code, caught.value.ordinal) == ("unintended_change", 0)
    explicit = swapped.replace("REFERENCES p", "REFERENCES p(a,b)")
    assert _edit(original, p=explicit) == _document(explicit)


def test_exact_names_use_sqlite_ascii_matching_and_forward_references():
    parent = 'CREATE TABLE "Ä.P" ("A.1", "b""2", PRIMARY KEY ("A.1", "b""2"))'
    swapped = parent.replace('KEY ("A.1", "b""2")', 'KEY ("b""2", "A.1")')
    other = parent.replace("Ä", "ä")
    changed_other = swapped.replace("Ä", "ä")
    child = 'CREATE TABLE c(x, y, FOREIGN KEY(x,y) REFERENCES "Ä.p")'
    original = _document(child, parent, other)
    assert _edit(original, **{"ä.P": changed_other}) == _document(
        child, parent, changed_other
    )
    with pytest.raises(SQLiteDesignError) as caught:
        _edit(original, **{"Ä.P": swapped})
    assert (caught.value.code, caught.value.ordinal) == ("unintended_change", 0)
    explicit = child.replace('"Ä.p"', '"Ä.p"("a.1", "B""2")')
    assert _edit(original, **{"Ä.P": swapped, "c": explicit}) == _document(
        explicit, swapped, other
    )


def test_single_column_implicit_key_cannot_switch_to_another_unique_column():
    parent = "CREATE TABLE p(a INTEGER PRIMARY KEY, b INTEGER UNIQUE)"
    child = "CREATE TABLE c(x REFERENCES p)"
    updated = "CREATE TABLE p(a INTEGER UNIQUE, b INTEGER PRIMARY KEY)"
    with pytest.raises(SQLiteDesignError) as caught:
        _edit(_document(parent, child), p=updated)
    assert (caught.value.code, caught.value.ordinal) == ("unintended_change", 2)


def test_index_reordering_table_columns_keeps_named_and_auxiliary_term_identity():
    table = 'CREATE TABLE t("id.p" TEXT PRIMARY KEY, label TEXT) WITHOUT ROWID'
    index = (
        'CREATE UNIQUE INDEX "i.x" ON t(lower(label) DESC, label COLLATE NOCASE) '
        'WHERE "id.p" IS NOT NULL'
    )
    updated = 'CREATE TABLE t(label TEXT, extra, "id.p" TEXT PRIMARY KEY) WITHOUT ROWID'
    original = _document(table, index)
    edited = _edit(original, t=updated)
    assert [term.cid for term in original.objects[1].index.terms] == [-2, 1, 0]
    assert [term.cid for term in edited.objects[1].index.terms] == [-2, 0, 2]
    assert edited.objects[1].index.terms[-1].key is False
    assert edited == _document(updated, index)
    assert (
        export_sqlite_sql(edited, validate=validate_sqlite_definitions)
        == updated + ";\n" + index + ";\n"
    )


@pytest.mark.parametrize("resubmit", [False, True])
def test_unchanged_index_cannot_inherit_a_new_collation(resubmit):
    table = "CREATE TABLE t(id, label TEXT)"
    index = "CREATE INDEX ix ON t(label)"
    updated = "CREATE TABLE t(id, note, label TEXT COLLATE NOCASE)"
    edits = [SQLiteEdit(kind="table", name="t", sql=updated)]
    if resubmit:
        edits.append(SQLiteEdit(kind="index", name="ix", sql=index))
    with pytest.raises(SQLiteDesignError) as caught:
        edit_sqlite_document(
            _document(table, index), tuple(edits), validate=validate_sqlite_definitions
        )
    assert (caught.value.code, caught.value.ordinal) == ("unintended_change", 1)


def test_explicit_index_edit_can_change_key_semantics_with_column_movement():
    table = "CREATE TABLE t(id, label TEXT)"
    updated = "CREATE TABLE t(id, note, label TEXT COLLATE NOCASE)"
    changed = "CREATE UNIQUE INDEX ix ON t(label DESC)"
    edited = edit_sqlite_document(
        _document(table, "CREATE INDEX ix ON t(label)"),
        (
            SQLiteEdit(kind="table", name="t", sql=updated),
            SQLiteEdit(kind="index", name="ix", sql=changed),
        ),
        validate=validate_sqlite_definitions,
    )
    assert edited == _document(updated, changed)
    assert edited.objects[1].index.terms[0].collation == "NOCASE"
    assert export_sqlite_sql(edited, validate=validate_sqlite_definitions) == (
        updated + ";\n" + changed + ";\n"
    )


@pytest.mark.parametrize(
    "changed",
    [
        "CREATE UNIQUE INDEX ix ON t(label, id)",
        "CREATE INDEX ix ON t(id, label)",
        "CREATE INDEX ix ON t(label DESC, id)",
        "CREATE INDEX ix ON t(lower(label), id)",
        "CREATE INDEX ix ON t(label, id) WHERE id > 0",
    ],
)
def test_reinspection_may_not_substitute_an_index_during_a_cid_shift(changed):
    table = "CREATE TABLE t(id, label TEXT)"
    updated = "CREATE TABLE t(extra, id, label TEXT)"
    original = _document(table, "CREATE INDEX ix ON t(label, id)")
    edit = SQLiteEdit(kind="table", name="t", sql=updated)

    def different_index(batch):
        return validate_sqlite_definitions(
            (batch[0], batch[1].model_copy(update={"sql": changed}))
        )

    with pytest.raises(SQLiteDesignError) as caught:
        edit_sqlite_document(original, (edit,), validate=different_index)
    assert (caught.value.code, caught.value.ordinal) == ("unintended_change", 1)


@pytest.mark.parametrize("edit_table", [False, True])
@pytest.mark.parametrize(
    ("position", "change"),
    [
        (0, {"cid": 0}),  # new column, not label
        (0, {"cid": 100}),
        (0, {"key": False}),
        (0, {"descending": True}),
        (0, {"seqno": 1}),
        (1, {"cid": -1}),  # expression vs rowid
        (2, {"cid": -2}),
    ],
)
def test_same_index_sql_does_not_hide_mismatched_native_terms(
    position, change, edit_table
):
    table = "CREATE TABLE t(note, label TEXT)"
    index_sql = "CREATE INDEX ix ON t(label, lower(label))"
    if edit_table:
        original = _document("CREATE TABLE t(label TEXT)", index_sql)
        edit = SQLiteEdit(kind="table", name="t", sql=table)
    else:
        original = _document(table, index_sql)
        edit = SQLiteEdit(kind="index", name="ix", sql=index_sql)

    def inconsistent_evidence(batch):
        fresh = validate_sqlite_definitions(batch)
        table, index = fresh.objects
        fields = index.model_dump(exclude={"fingerprint"})
        fields["index"]["terms"][position].update(change)
        return SQLiteCatalog(
            identity=fresh.identity,
            objects=(table, SQLiteObject.model_validate(fields)),
            warnings=fresh.warnings,
        )

    with pytest.raises(SQLiteDesignError) as caught:
        edit_sqlite_document(original, (edit,), validate=inconsistent_evidence)
    assert (caught.value.code, caught.value.ordinal) == ("unintended_change", 1)
