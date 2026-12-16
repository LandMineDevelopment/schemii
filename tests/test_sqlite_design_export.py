"""Round-trip synthetic, author-owned schemas only. No live SQL validator here."""

from dataclasses import replace
import hashlib
import json
from unittest.mock import Mock

import pytest

from schemii.common.sqlite.catalog import SQLiteCatalog, SQLiteObject
from schemii.schemii.designs.sqlite_definitions import SQLiteDesignError, SQLiteEdit
from schemii.schemii.designs.sqlite_document import (
    SQLiteDesignDocument,
    edit_sqlite_document,
    sqlite_document_from_catalog,
)
from schemii.schemii.designs.sqlite_export import export_sqlite_json, export_sqlite_sql
from tests.test_sqlite_catalog import _MIXED, _inspect

pytest_plugins = ["tests.test_sqlite_catalog"]


def test_unrelated_edit_reload_recreate_has_zero_unintended_differences(publish):
    fixture = (
        _MIXED
        + """
        CREATE TABLE event(id INTEGER PRIMARY KEY AUTOINCREMENT, msg TEXT);
        CREATE TABLE extra(id INT) STRICT  ;
        CREATE INDEX ev ON event(msg) WHERE msg IS NOT NULL /* retain */  ;
        CREATE VIEW "lines" AS SELECT msg FROM event -- retain  ;  this
        ;
        CREATE TRIGGER audit AFTER INSERT ON event BEGIN
            /* SQL ; inside a body */ SELECT 'body;'; SELECT 1;
        END;
    """
    )
    old_sql = 'CREATE TABLE no_keys("rowid", "_rowid_", "oid")'
    new_sql = (
        'CREATE TABLE no_keys("rowid", "_rowid_", "oid", extra TEXT DEFAULT (\'a;b\'))'
    )
    source = _inspect(publish(fixture))
    desired = sqlite_document_from_catalog(source)
    expected = _inspect(publish(fixture.replace(old_sql, new_sql)))
    change = SQLiteEdit(kind="table", name="no_keys", sql=new_sql)
    checked = Mock(return_value=expected)
    edited = edit_sqlite_document(desired, (change,), validate=checked)
    assert checked.call_args.args[0] == edited.definitions()
    saved = export_sqlite_json(edited)
    reopened = SQLiteDesignDocument.model_validate_json(saved)
    assert export_sqlite_json(reopened) == saved
    assert reopened == edited and reopened.fingerprint == expected.fingerprint
    assert source.objects == desired.objects
    assert [
        old.name
        for old, new in zip(source.objects, reopened.objects, strict=True)
        if old != new
    ] == ["no_keys"]

    expected_script = "".join(
        item.sql + ("\n;\n" if item.name == "lines" else ";\n")
        for item in expected.objects
        if item.sql is not None and item.name != "sqlite_sequence"
    )

    def inspect_fixture(batch):
        # Only execute the known fixture, with exactly the exported bytes.
        statements = "".join(item.sql for item in batch)
        assert statements == expected_script
        return _inspect(publish(statements))

    script = export_sqlite_sql(reopened, validate=inspect_fixture)
    assert script == expected_script
    assert script == export_sqlite_sql(edited, validate=inspect_fixture)
    assert "sqlite_autoindex" not in script and "sqlite_sequence" not in script
    assert "-- retain  ;  this\n;\nCREATE TRIGGER" in script
    assert "/* SQL ; inside a body */ SELECT 'body;'; SELECT 1;" in script
    assert 'INSERT INTO "kid\'s.table"' not in script
    rebuilt = _inspect(publish(script))
    assert rebuilt.objects == expected.objects
    assert rebuilt.warnings == source.warnings
    assert rebuilt.fingerprint == reopened.fingerprint
    assert sqlite_document_from_catalog(rebuilt) == edited


def test_export_is_canonical_across_private_bindings_and_key_order(publish):
    catalog = _inspect(publish('CREATE TABLE "" ("x" TEXT DEFAULT \'Ü\')'))
    identity = replace(
        catalog.identity,
        owner_id="private-owner",
        profile_id="private-profile",
        role="private-role",
        resource=replace(
            catalog.identity.resource,
            parts=("/private/fixture.db", "secret-value"),
            generation=32,
        ),
    )
    other = catalog.model_copy(update={"identity": identity})
    document = sqlite_document_from_catalog(other)
    saved = export_sqlite_json(document)
    assert saved == export_sqlite_json(sqlite_document_from_catalog(catalog))
    assert set(json.loads(saved)) == {
        "version",
        "engine",
        "namespace",
        "warnings",
        "objects",
        "fingerprint",
    }
    assert json.loads(saved)["engine"] == "sqlite"
    assert json.loads(saved)["version"] == 1
    assert saved == json.dumps(
        json.loads(saved), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    assert "Ü" in saved
    script = export_sqlite_sql(document, validate=Mock(return_value=catalog))
    for token in (
        "private",
        "secret-value",
        "identity",
        "generation",
        "credentials",
        "snapshot_",
        "profile_id",
    ):
        assert token not in saved + script
    # A metadata store can order JSON object keys differently.
    shuffled = json.dumps(dict(reversed(list(json.loads(saved).items()))))
    assert (
        export_sqlite_json(SQLiteDesignDocument.model_validate_json(shuffled)) == saved
    )
    schema = json.loads(saved)
    schema.pop("engine")
    fingerprint = schema.pop("fingerprint")
    raw = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    assert hashlib.sha256(raw.encode()).hexdigest() == fingerprint
    with pytest.raises(SQLiteDesignError, match="invalid_document"):
        export_sqlite_json(other)
    with pytest.raises(SQLiteDesignError, match="invalid_document"):
        export_sqlite_json(document.model_copy(update={"fingerprint": "wrong"}))


def test_empty_document_is_roundtrippable(publish):
    catalog = _inspect(publish("PRAGMA user_version=1"))
    document = sqlite_document_from_catalog(catalog)
    assert document.objects == document.definitions() == document.eligibility == ()
    assert (
        SQLiteDesignDocument.model_validate_json(export_sqlite_json(document))
        == document
    )
    validate = Mock(return_value=catalog)
    assert export_sqlite_sql(document, validate=validate) == ""
    validate.assert_called_once_with(())


@pytest.mark.parametrize(
    ("ddl", "reason"),
    [
        ("CREATE VIEW lost AS SELECT * FROM absent", "view_columns_unavailable"),
        ("CREATE TABLE child(x REFERENCES absent)", "unresolved_foreign_key"),
        ("CREATE VIRTUAL TABLE docs USING fts5(body)", "virtual_table_uninspected"),
        ("CREATE TABLE stat(x); ANALYZE", "internal_table"),
    ],
)
def test_protected_schema_keeps_all_source_but_blocks_partial_output(
    publish, ddl, reason
):
    catalog = _inspect(publish(ddl + "; CREATE TABLE other(x)"))
    document = sqlite_document_from_catalog(catalog)
    restored = SQLiteDesignDocument.model_validate_json(export_sqlite_json(document))
    assert restored.objects == catalog.objects and restored.warnings == catalog.warnings
    assert not any(entry.editable for entry in restored.eligibility)
    by_name = {
        obj.name: entry
        for obj, entry in zip(restored.objects, restored.eligibility, strict=True)
    }
    if reason == "virtual_table_uninspected":
        assert by_name["docs_content"].reason == "possible_shadow_table"
        assert by_name["other"].reason == "table_flags_unavailable"
    else:
        assert by_name["other"].reason == "protected_schema"
    validate = Mock()
    with pytest.raises(SQLiteDesignError) as raised:
        export_sqlite_sql(restored, validate=validate)
    assert raised.value.code == reason
    assert restored.eligibility[raised.value.ordinal].reason == reason
    edit = SQLiteEdit(kind="table", name="other", sql="CREATE TABLE other(x TEXT)")
    with pytest.raises(SQLiteDesignError, match=reason):
        edit_sqlite_document(restored, (edit,), validate=validate)
    validate.assert_not_called()


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"columns": None}, "columns_unavailable"),
        ({"strict": None}, "table_metadata_unavailable"),
        ({"sql": None}, "definition_unavailable"),
        ({"warnings": ("future_unknown_coverage",)}, "unknown_metadata"),
        ({"sql": "CREATE TABLE t(x) /* unfinished"}, "incomplete_definition"),
    ],
)
def test_missing_ambiguous_and_unknown_evidence_fails_closed(publish, fields, reason):
    native = _inspect(publish("CREATE TABLE t(x)"))
    item = SQLiteObject(
        **(native.objects[0].model_dump(exclude={"fingerprint"}) | fields)
    )
    catalog = SQLiteCatalog(
        identity=native.identity, objects=(item,), warnings=native.warnings
    )
    document = sqlite_document_from_catalog(catalog)
    assert SQLiteDesignDocument.model_validate_json(
        export_sqlite_json(document)
    ).objects == (item,)
    validate = Mock()
    with pytest.raises(SQLiteDesignError) as raised:
        export_sqlite_sql(document, validate=validate)
    assert (raised.value.code, raised.value.ordinal) == (reason, 0)
    validate.assert_not_called()


def test_invalid_fresh_evidence_or_peer_rejection_never_returns_sql(publish):
    native = _inspect(publish("CREATE TABLE t(x UNIQUE)"))
    document = sqlite_document_from_catalog(native)
    changed = _inspect(publish("CREATE TABLE t(x)"))
    with pytest.raises(SQLiteDesignError, match="recreation_mismatch"):
        export_sqlite_sql(document, validate=Mock(return_value=changed))
    with pytest.raises(SQLiteDesignError, match="invalid_catalog"):
        export_sqlite_sql(document, validate=Mock(return_value=None))
    error = SQLiteDesignError("unsupported_statement", 0)
    with pytest.raises(SQLiteDesignError) as raised:
        export_sqlite_sql(document, validate=Mock(side_effect=error))
    assert raised.value is error


def test_unknown_schema_coverage_survives_json_and_prevents_recreation(publish):
    native = _inspect(publish("CREATE TABLE t(x)"))
    unknown = SQLiteCatalog(
        identity=native.identity,
        objects=native.objects,
        warnings=(*native.warnings, "future_coverage"),
    )
    document = sqlite_document_from_catalog(unknown)
    assert "future_coverage" in export_sqlite_json(document)
    assert not document.eligibility[0].editable
    validate = Mock()
    with pytest.raises(SQLiteDesignError, match="unknown_metadata"):
        export_sqlite_sql(document, validate=validate)
    validate.assert_not_called()
