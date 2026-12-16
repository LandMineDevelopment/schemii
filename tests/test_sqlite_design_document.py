"""Offline desired state checks with native evidence from known fixture SQL."""

from dataclasses import replace
import json
from unittest.mock import Mock

from pydantic import ValidationError
import pytest

from schemii.common.sqlite.catalog import SQLiteCatalog, SQLiteObject
from schemii.schemii.designs.sqlite_definitions import (
    SQLiteDefinition,
    SQLiteDesignError,
    SQLiteEdit,
)
from schemii.schemii.designs.sqlite_document import (
    SQLiteDesignDocument,
    edit_sqlite_document,
    sqlite_document_from_catalog,
)
from tests.test_sqlite_catalog import _MIXED, _inspect

pytest_plugins = ["tests.test_sqlite_catalog"]


def test_ordered_native_metadata_and_eligibility_are_distinct(publish):
    catalog = _inspect(publish(_MIXED))
    source = catalog.model_dump_json()
    document = sqlite_document_from_catalog(catalog)
    assert document.objects == catalog.objects
    assert document.warnings == catalog.warnings
    assert document.fingerprint == catalog.fingerprint
    assert all(item.protected for item in document.objects)
    definitions = document.definitions()
    assert [(d.ordinal, d.kind, d.name, d.table_name, d.sql) for d in definitions] == [
        (i, item.kind, item.name, item.table_name, item.sql)
        for i, item in enumerate(catalog.objects)
        if item.sql is not None
    ]
    assert [entry.ordinal for entry in document.eligibility if entry.editable] == [
        d.ordinal for d in definitions
    ]
    auxiliary = [e for e in document.eligibility if e.role == "auxiliary"]
    assert {document.objects[e.ordinal].index.origin for e in auxiliary} == {"pk", "u"}
    assert all(e.reason == "automatic_index" and not e.editable for e in auxiliary)
    assert all(e.reason is None for e in document.eligibility if e.editable)
    assert document.objects[0].primary_key == ("B.列", "A col")
    assert document.objects[1].columns[0].declared_type == ""
    assert document.objects[1].columns[6].generated == "stored"
    with pytest.raises(ValidationError):
        document.objects[1].sql = "changed"
    assert catalog.model_dump_json() == source


def test_batch_edits_reinspect_native_types_keys_indexes_view_and_trigger(publish):
    before = [
        'CREATE TABLE "Ä" (k TEXT, v)',
        'CREATE TABLE "ä" (k)',
        'CREATE INDEX "i.x" ON "Ä" (v)',
        'CREATE VIEW v AS SELECT k FROM "Ä"',
        'CREATE TRIGGER "Ä" AFTER INSERT ON "Ä" BEGIN SELECT 1; END',
    ]
    after = [
        'CREATE TABLE "Ä" (k TEXT COLLATE NOCASE, v REAL DEFAULT 2.0, '
        "PRIMARY KEY (v,k), UNIQUE (k), CHECK (v > 0)) STRICT, WITHOUT ROWID",
        before[1],
        'CREATE UNIQUE INDEX "i.x" ON "Ä" (lower(k) DESC) WHERE v > 1',
        'CREATE VIEW v AS SELECT k, v FROM "Ä"',
        'CREATE TRIGGER "Ä" AFTER INSERT ON "Ä" BEGIN SELECT 2; SELECT 3; END',
    ]
    catalog = _inspect(publish(";".join(before)))
    original = sqlite_document_from_catalog(catalog)
    expected = _inspect(publish(";".join(after)))
    # No interpreter for submitted edits in this layer. The trusted callback
    # supplies fresh evidence for the known batch, including new autoindexes.
    validate = Mock(return_value=expected)
    edits = tuple(
        SQLiteEdit(kind=obj.kind, name=obj.name, sql=after[i] + ";\n")
        for i, obj in reversed(list(enumerate(original.objects)))
        if before[i] != after[i]
    )
    result = edit_sqlite_document(original, edits, validate=validate)
    validate.assert_called_once()
    (batch,) = validate.call_args.args
    assert [d.ordinal for d in batch] == list(range(len(before)))
    assert [d.sql for d in batch] == [
        new + ";\n" if new != old else old
        for old, new in zip(before, after, strict=True)
    ]
    assert result == sqlite_document_from_catalog(expected)
    assert original.fingerprint != result.fingerprint
    assert [item.sql for item in original.objects] == before
    table = result.objects[0]
    assert table.strict and table.without_rowid
    assert table.primary_key == ("v", "k")
    assert table.columns[1].declared_type == "REAL"
    assert table.columns[1].default_sql == "2.0"
    assert [d.sql for d in result.definitions()] == after
    assert "Ä" not in repr(batch) + repr(edits) + repr(result)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (("table", "T", "unused"), "unknown_object"),
        (("view", "t", "unused"), "unknown_object"),
        (("table", "t", " \t"), "invalid_definition"),
        (("table", "t", "a\0b"), "invalid_definition"),
        (("index", "sqlite_autoindex_t_1", "unused"), "automatic_index"),
        (None, "duplicate_edit"),
    ],
)
def test_invalid_edits_never_reach_the_validator(publish, change, reason):
    document = sqlite_document_from_catalog(
        _inspect(publish("CREATE TABLE t(x UNIQUE)"))
    )
    kind, name, sql = change or ("table", "t", "CREATE TABLE t(x)")
    edit = SQLiteEdit(kind=kind, name=name, sql=sql)
    validate = Mock()
    with pytest.raises(SQLiteDesignError) as raised:
        edit_sqlite_document(
            document, (edit,) if change else (edit, edit), validate=validate
        )
    assert raised.value.code == reason
    validate.assert_not_called()


def test_validation_error_preserves_ordinal_with_auxiliary_gaps(publish):
    catalog = _inspect(
        publish("CREATE TABLE t(x UNIQUE); CREATE VIEW v AS SELECT x FROM t")
    )
    document = sqlite_document_from_catalog(catalog)
    edit = SQLiteEdit(kind="view", name="v", sql="untrusted extra statement")
    error = SQLiteDesignError("unsupported_statement", 2)
    validate = Mock(side_effect=error)
    with pytest.raises(SQLiteDesignError) as raised:
        edit_sqlite_document(document, (edit,), validate=validate)
    assert raised.value is error and raised.value.ordinal == 2
    assert "untrusted" not in str(raised.value)
    assert [d.ordinal for d in validate.call_args.args[0]] == [0, 2]
    assert document.objects == catalog.objects


def test_strict_table_retains_spaces_before_optional_terminator(publish):
    original = sqlite_document_from_catalog(_inspect(publish("CREATE TABLE t(x)")))
    sql = "  CREATE TABLE t(x TEXT) STRICT  ;\n"
    after = _inspect(publish(sql))
    edited = edit_sqlite_document(
        original,
        (SQLiteEdit(kind="table", name="t", sql=sql),),
        validate=Mock(return_value=after),
    )
    assert edited.objects[0].sql == "CREATE TABLE t(x TEXT) STRICT  "
    assert edited.fingerprint == after.fingerprint


def test_stale_copies_are_rejected_before_batch_validation(publish):
    document = sqlite_document_from_catalog(_inspect(publish("CREATE TABLE t(x)")))
    validate = Mock()
    for fields in ({"objects": ()}, {"engine": "other"}, {"version": False}):
        stale = document.model_copy(update=fields)
        with pytest.raises(SQLiteDesignError, match="invalid_document"):
            edit_sqlite_document(stale, (), validate=validate)
    validate.assert_not_called()


def test_autoincrement_causes_implicit_sequence_only_as_auxiliary(publish):
    manual = "CREATE TABLE t(id INTEGER PRIMARY KEY)"
    automatic = "CREATE TABLE t(id INTEGER PRIMARY KEY AUTOINCREMENT)"
    extra = "; CREATE TABLE other(y)"
    plain = _inspect(publish(manual + extra))
    generated = _inspect(publish(automatic + extra))
    original = sqlite_document_from_catalog(plain)
    updated = edit_sqlite_document(
        original,
        (SQLiteEdit(kind="table", name="t", sql=automatic),),
        validate=Mock(return_value=generated),
    )
    assert updated.objects[1].name == "sqlite_sequence"
    assert updated.eligibility[1].reason == "automatic_sequence"
    assert [d.ordinal for d in updated.definitions()] == [0, 2]
    assert (
        edit_sqlite_document(
            updated,
            (SQLiteEdit(kind="table", name="t", sql=manual),),
            validate=Mock(return_value=plain),
        )
        == original
    )


@pytest.mark.parametrize(
    ("returned", "code"),
    [
        ("CREATE TABLE other(x INT); CREATE TABLE u(y)", "identity_mismatch"),
        ("CREATE TABLE u(y); CREATE TABLE t(x INT)", "identity_mismatch"),
        ("CREATE TABLE t(x TEXT); CREATE TABLE u(y)", "definition_mismatch"),
        ("CREATE TABLE t(x INT); CREATE TABLE u(y REAL)", "unintended_change"),
        ("CREATE TABLE t(x INT)", "object_set_changed"),
        (
            "CREATE TABLE t(x INT); CREATE TABLE u(y); CREATE TABLE z(a)",
            "object_set_changed",
        ),
    ],
)
def test_lost_reordered_or_unintended_changes_are_rejected(publish, returned, code):
    catalog = _inspect(publish("CREATE TABLE t(x); CREATE TABLE u(y)"))
    document = sqlite_document_from_catalog(catalog)
    edit = SQLiteEdit(kind="table", name="t", sql="CREATE TABLE t(x INT)")
    validate = Mock(return_value=_inspect(publish(returned)))
    with pytest.raises(SQLiteDesignError) as raised:
        edit_sqlite_document(document, (edit,), validate=validate)
    assert raised.value.code == code
    assert document.objects == catalog.objects


def test_reinspection_cannot_retarget_trigger_or_change_unedited_view(publish):
    prefix = "CREATE TABLE t(x); CREATE TABLE u(x); "
    trigger = "CREATE TRIGGER t AFTER INSERT ON t BEGIN SELECT 1; END"
    changed = trigger.replace("ON t", "ON u")
    original = sqlite_document_from_catalog(_inspect(publish(prefix + trigger)))
    with pytest.raises(SQLiteDesignError, match="identity_mismatch"):
        edit_sqlite_document(
            original,
            (SQLiteEdit(kind="trigger", name="t", sql=changed),),
            validate=Mock(return_value=_inspect(publish(prefix + changed))),
        )
    view = "CREATE VIEW v AS SELECT * FROM t"
    original = sqlite_document_from_catalog(_inspect(publish(prefix + view)))
    # Even identical CREATE text can describe a different derived view.
    with pytest.raises(SQLiteDesignError, match="unintended_change"):
        edit_sqlite_document(
            original,
            (SQLiteEdit(kind="table", name="t", sql="CREATE TABLE t(x, y)"),),
            validate=Mock(
                return_value=_inspect(
                    publish("CREATE TABLE t(x, y); CREATE TABLE u(x); " + view)
                )
            ),
        )


def test_ambiguous_and_foreign_catalog_evidence_is_rejected(publish):
    catalog = _inspect(publish("CREATE TABLE t(x)"))
    alias = SQLiteObject(
        **{**catalog.objects[0].model_dump(exclude={"fingerprint"}), "name": "T"}
    )
    ambiguous = SQLiteCatalog(
        identity=catalog.identity,
        objects=(*catalog.objects, alias),
        warnings=catalog.warnings,
    )
    identity = replace(
        catalog.identity,
        resource=replace(catalog.identity.resource, backend="postgres"),
    )
    for candidate in (
        ambiguous,
        catalog.model_copy(update={"identity": identity}),
        catalog.model_copy(update={"fingerprint": "a" * 64}),
    ):
        with pytest.raises(SQLiteDesignError, match="invalid_catalog"):
            sqlite_document_from_catalog(candidate)


def test_strict_closed_desired_shape_and_content_hash(publish):
    document = sqlite_document_from_catalog(_inspect(publish(_MIXED)))
    payload = document.model_dump(mode="json")
    for replacement in [
        {"engine": "postgres"},
        {"version": 2},
        {"version": True},
        {"namespace": "temp"},
        {"identity": {}},
        {"warnings": []},
        {"objects": payload["objects"][::-1]},
        {"fingerprint": "0" * 64},
    ]:
        with pytest.raises(ValidationError):
            SQLiteDesignDocument.model_validate_json(json.dumps(payload | replacement))
    payload["objects"][0]["sql"] += " /* secret */"
    with pytest.raises(ValidationError, match="fingerprint") as raised:
        SQLiteDesignDocument.model_validate_json(json.dumps(payload))
    assert "secret" not in str(raised.value)
    for field in ("ordinal", "revision", "identity"):
        with pytest.raises(ValidationError):
            SQLiteEdit(kind="table", name="n", sql="private", **{field: 1})
    with pytest.raises(ValidationError):
        SQLiteDefinition(
            ordinal=False, kind="view", name="v", table_name="v", sql="sql"
        )
