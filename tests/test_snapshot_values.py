"""Native snapshot browse plans and formatting, without live service wiring."""

import csv
from io import StringIO
import json

import pytest

from schemii.common.sqlite.browse import BROWSE_LIMIT, compile_browse
from schemii.common.sqlite.reader import ReadBudget, ReadResult, SnapshotReadError
from schemii.schemii.console.snapshot_values import (
    CSV_LIMIT,
    PAGE_LIMIT,
    format_csv,
    format_page,
)
from tests import test_sqlite_catalog as catalog_tests
from tests.test_sqlite_reader import _binding, _fails

publish = catalog_tests.publish


def _browse(store, catalog, name):
    reader, digest = store
    plan = compile_browse(catalog, name)
    assert plan.parameters == (1000, 0)
    assert plan.sql.endswith(" LIMIT ? OFFSET ?")
    result = reader.read(_binding, plan.sql, plan.parameters, expected_sha256=digest)
    return plan, result


def _records(data):
    return list(csv.reader(StringIO(data.decode("utf-8"), newline=""), strict=True))


def test_exact_quoted_names_and_native_primary_key_order(publish):
    store = publish("""
        CREATE TABLE " Private.""列 " (
            "X.""Y" TEXT NOT NULL, b INTEGER NOT NULL, payload,
            PRIMARY KEY ("X.""Y" COLLATE NOCASE DESC, b ASC)
        ) WITHOUT ROWID;
        CREATE TRIGGER " Private.""列 " AFTER UPDATE ON " Private.""列 "
            BEGIN SELECT raise(ABORT, 'unused'); END;
        INSERT INTO " Private.""列 " VALUES ('A', 9, ''), ('b', 7, 0), ('B', 1, NULL);
        CREATE TABLE "a""; SELECT 1; --" ("a.b" INTEGER PRIMARY KEY, data);
        INSERT INTO "a""; SELECT 1; --" VALUES (5, 'second'), (-1, 'first');
    """)
    catalog = catalog_tests._inspect(store)
    name = ' Private."列 '
    plan, result = _browse(store, catalog, name)
    assert plan.stable_key
    assert 'FROM "main"." Private.""列 "' in plan.sql
    assert (
        'ORDER BY "X.""Y" COLLATE "NOCASE" DESC, "b" COLLATE "BINARY" ASC' in plan.sql
    )
    assert "Private" not in repr(plan) and "SELECT" not in repr(plan)
    assert result.columns == ('X."Y', "b", "payload")
    assert result.rows == (("B", 1, None), ("b", 7, 0), ("A", 9, ""))
    assert not plan.possibly_incomplete(result)
    plan, result = _browse(store, catalog, 'a"; SELECT 1; --')
    assert plan.stable_key and 'ORDER BY "a.b" ASC' in plan.sql
    assert result.rows == ((-1, "first"), (5, "second"))
    for wrong in (name.lower(), name.strip(), "main." + name, "Private", None, True):
        with _fails("snapshot_denied"):
            compile_browse(catalog, wrong)


def test_nullable_and_conditional_keys_are_not_row_identities(publish):
    store = publish("""
        CREATE TABLE loose(id TEXT PRIMARY KEY, x NOT NULL, y, UNIQUE(x, y));
        CREATE UNIQUE INDEX conditional ON loose(x) WHERE y IS NOT NULL;
        CREATE UNIQUE INDEX expression ON loose(lower(x));
        INSERT INTO loose VALUES(NULL, 'X', NULL), (NULL, 'Y', NULL);
        CREATE TABLE tricky(id INTEGER PRIMARY KEY DESC, x);
        INSERT INTO tricky VALUES(NULL, 'x'), (NULL, 'x');
        CREATE TABLE plain("rowid", "_rowid_", "oid");
        CREATE TABLE alternate(id TEXT PRIMARY KEY, x NOT NULL, y TEXT NOT NULL);
        CREATE UNIQUE INDEX different ON alternate(y COLLATE RTRIM ASC, x DESC);
        INSERT INTO alternate VALUES(NULL, 1, 'ab'), (NULL, 3, 'ab '), (NULL, 4, 'bb');
    """)
    catalog = catalog_tests._inspect(store)
    for name in ("loose", "tricky", "plain"):
        plan, result = _browse(store, catalog, name)
        assert not plan.stable_key and "ORDER BY" not in plan.sql
        assert len(result.rows) == (0 if name == "plain" else 2)
    plan, result = _browse(store, catalog, "alternate")
    assert plan.stable_key
    assert 'ORDER BY "y" COLLATE "RTRIM" ASC, "x" COLLATE "BINARY" DESC' in plan.sql
    assert result.rows == ((None, 3, "ab "), (None, 1, "ab"), (None, 4, "bb"))


def test_key_must_fit_reader_sql_bytes_or_use_an_alternative(publish):
    long_name = "列" * 2800
    store = publish(f"""
        CREATE TABLE wide("{long_name}" INTEGER PRIMARY KEY);
        CREATE TABLE other("{long_name}" INTEGER PRIMARY KEY, n NOT NULL UNIQUE);
        INSERT INTO other VALUES (1, 9), (2, 4);
    """)
    catalog = catalog_tests._inspect(store)
    plan, result = _browse(store, catalog, "wide")
    assert not plan.stable_key and not plan.possibly_incomplete(result)
    plan, result = _browse(store, catalog, "other")
    assert plan.stable_key and 'ORDER BY "n"' in plan.sql
    assert result.rows == ((2, 4), (1, 9))


def test_refuse_views_hidden_internal_ambiguous_and_uninspected_tables(publish):
    store = publish(
        catalog_tests._MIXED
        + """
        CREATE TABLE seq(id INTEGER PRIMARY KEY AUTOINCREMENT);
        CREATE TABLE pragma_private(value);
    """
    )
    catalog = catalog_tests._inspect(store)
    for name in ("over.view", "kid's.table", "sqlite_sequence", "pragma_private", ""):
        with _fails("snapshot_denied"):
            compile_browse(catalog, name)
    table = catalog_tests._objects(catalog)["table", "typed"]
    for objects in (
        (table, table),
        (table.model_copy(update={"columns": None}),),
        (table.model_copy(update={"warnings": ("unknown_coverage",)}),),
        (
            table.model_copy(
                update={"columns": (table.columns[0].model_copy(update={"hidden": 1}),)}
            ),
        ),
    ):
        with _fails("snapshot_denied"):
            compile_browse(catalog.model_copy(update={"objects": objects}), "typed")
    with _fails("snapshot_denied"):
        compile_browse(catalog.model_copy(update={"namespace": "temp"}), "typed")
    mixed = catalog_tests._inspect(
        publish("""
        CREATE VIRTUAL TABLE docs USING fts5(body);
        CREATE TABLE ordinary (id INTEGER PRIMARY KEY);
    """)
    )
    for name in ("docs", "docs_content", "ordinary"):
        with _fails("snapshot_denied"):
            compile_browse(mixed, name)


@pytest.mark.parametrize("key", ["", "INTEGER PRIMARY KEY"])
def test_browse_once_then_page_and_export_only_the_retained_window(
    publish, monkeypatch, key
):
    store = publish(f"""
        CREATE TABLE items(i {key});
        WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i < 1010)
        INSERT INTO items SELECT i FROM seq;
    """)
    catalog = catalog_tests._inspect(store)
    _, closed = catalog_tests._observe(monkeypatch)
    plan, result = _browse(store, catalog, "items")
    assert plan.stable_key == bool(key)
    assert len(result.rows) == BROWSE_LIMIT == 1000
    assert plan.possibly_incomplete(result)
    assert closed == [True]
    check = ReadBudget.start().check
    for offset in (0, 10, 990):
        page = format_page(result, offset=offset, limit=10, check=check)
        assert page["has_more"] == (offset < 990)
        assert page["total_rows"] == BROWSE_LIMIT
        assert [row[0]["value"] for row in page["rows"]] == [
            str(row[0]) for row in result.rows[offset : offset + 10]
        ]
    assert _records(format_csv(result, check=check)) == [["i"]] + [
        [str(row[0])] for row in result.rows
    ]
    assert closed == [True]
    reader, digest = store
    # No implicit LIMIT on user SQL, and no fallback to a second query.
    with _fails("snapshot_limit"):
        reader.read(_binding, "SELECT i FROM items", expected_sha256=digest)


def test_original_storage_classes_duplicate_aliases_and_empty_result(publish):
    reader, digest = publish(catalog_tests._MIXED)
    check = ReadBudget.start().check
    empty = reader.read(_binding, "SELECT * FROM typed", expected_sha256=digest)
    assert format_page(empty, offset=0, limit=5, check=check) == {
        "columns": ["id", "payload"],
        "rows": [],
        "offset": 0,
        "limit": 5,
        "total_rows": 0,
        "has_more": False,
    }
    assert format_csv(empty, check=check) == b'"id","payload"\r\n'
    blob = bytes(range(256))
    result = reader.read(
        _binding,
        'SELECT n, ? AS n, ? AS n, ? AS n, ? AS n, ? AS n FROM "kid\'s.table"',
        (-(2**63), 2**63 - 1, -0.0, "private 海\0", blob),
        expected_sha256=digest,
    )
    page = format_page(result, offset=0, limit=PAGE_LIMIT, check=check)
    assert json.loads(json.dumps(page, allow_nan=False)) == page
    assert page["columns"] == ["n"] * 6
    assert [row[0] for row in page["rows"]] == [
        {"storage_class": "integer", "value": "7"},
        {"storage_class": "text", "value": "007"},
        {
            "storage_class": "blob",
            "preview_hex": "1200",
            "byte_length": 2,
            "truncated": False,
        },
        {"storage_class": "null", "value": None},
    ]
    assert page["rows"][0][1:] == [
        {"storage_class": "integer", "value": "-9223372036854775808"},
        {"storage_class": "integer", "value": "9223372036854775807"},
        {"storage_class": "real", "value": "-0.0"},
        {"storage_class": "text", "value": "private 海\0"},
        {
            "storage_class": "blob",
            "preview_hex": blob[:32].hex(),
            "byte_length": 256,
            "truncated": True,
        },
    ]
    page["rows"][0][-1]["preview_hex"] = "edited"
    data = format_csv(result, check=check)
    records = _records(data)
    assert records[0] == ["n"] * 6
    assert [row[0] for row in records[1:]] == ["7", "007", r"\x1200", r"\N"]
    assert records[1][1:] == [
        "-9223372036854775808",
        "9223372036854775807",
        "-0.0",
        "private 海\\0",
        "\\x" + blob.hex(),
    ]
    for value in (page, result, data):
        assert "private 海" not in str(value) + repr(value)


def test_nonfinite_reals_and_empty_blob_are_unambiguous():
    result = ReadResult(
        ("n",) * 5, ((float("inf"), float("-inf"), float("nan"), b"", ""),)
    )
    check = ReadBudget.start().check
    page = format_page(result, offset=0, limit=1, check=check)
    assert json.loads(json.dumps(page, allow_nan=False))["rows"][0] == [
        {"storage_class": "real", "value": "Infinity"},
        {"storage_class": "real", "value": "-Infinity"},
        {"storage_class": "real", "value": "NaN"},
        {
            "storage_class": "blob",
            "preview_hex": "",
            "byte_length": 0,
            "truncated": False,
        },
        {"storage_class": "text", "value": ""},
    ]
    assert _records(format_csv(result, check=check))[1] == [
        "Infinity",
        "-Infinity",
        "NaN",
        r"\x",
        "",
    ]


def test_csv_numeric_text_is_distinct_reversible_and_charged_to_the_limit():
    numbers = (
        42,
        1.25,
        2**63 - 1,
        -(2**63),
        -0.0,
        1e23,
        1e-12,
        float("inf"),
        float("-inf"),
        float("nan"),
    )
    labels = (
        "42",
        "1.25",
        "9223372036854775807",
        "-9223372036854775808",
        "-0.0",
        "1e+23",
        "1e-12",
        "Infinity",
        "-Infinity",
        "NaN",
    )
    escaped = tuple("'" + label for label in labels)
    result = ReadResult(("42", "1.25", "NaN"), tuple(zip(numbers, labels, escaped)))
    check = ReadBudget.start().check
    data = format_csv(result, check=check)
    header, *rows = _records(data)
    assert header == ["42", "1.25", "NaN"]
    assert rows == [[text, "'" + text, "''" + text] for text in labels]
    assert format_csv(result, check=check, max_bytes=len(data)) == data
    with _fails("snapshot_limit"):
        format_csv(result, check=check, max_bytes=len(data) - 1)


def test_csv_quotes_nulls_binary_formula_headers_and_exact_byte_budget():
    result = ReadResult(
        ("=danger", " +test", "\tkey", "\nval", "a,b", 'a"b', "海"),
        (
            ("@sum", "-7", -7, None, "", 'a\r\n"b', b"\x00\xff"),
            (r"\N", r"\x00ff", "'=text", "\ufeff=1", "\rtext", "＠danger", "é\0"),
        ),
    )
    check = ReadBudget.start().check
    expected = (
        '"\'=danger","\' +test","\'\tkey","\'\nval","a,b","a""b","海"\r\n'
        '"\'@sum","\'-7","-7","\\N","","a\r\n""b","\\x00ff"\r\n'
        '"\\\\N","\\\\x00ff","\'\'=text","\'\ufeff=1","\'\rtext","\'＠danger","é\\0"\r\n'
    ).encode()
    assert format_csv(result, check=check, max_bytes=len(expected)) == expected
    for limit in (1, len(expected) - 1):
        with _fails("snapshot_limit"):
            format_csv(result, check=check, max_bytes=limit)
    for limit in (True, 0, -1, CSV_LIMIT + 1):
        with _fails("snapshot_invalid"):
            format_csv(result, check=check, max_bytes=limit)


@pytest.mark.parametrize("code", ["snapshot_cancelled", "snapshot_timeout"])
def test_stop_inside_page_or_csv_discards_in_progress_output(code):
    result = ReadResult(("n",), ((b"large" * 10000,),) * 10)
    for render in (format_page, format_csv):
        calls = 0

        def check():
            nonlocal calls
            calls += 1
            if calls == 6:
                raise SnapshotReadError(code)

        kwargs = {"offset": 0, "limit": 10} if render is format_page else {}
        with _fails(code):
            render(result, check=check, **kwargs)
        assert calls == 6


def test_reject_invalid_offsets_rows_and_values_without_coercion():
    check = ReadBudget.start().check
    result = ReadResult(("private",), ())
    for offset, limit in (
        (False, 1),
        (1, 1),
        (-1, 1),
        (0, True),
        (0, 0),
        (0, PAGE_LIMIT + 1),
    ):
        with _fails("snapshot_invalid"):
            format_page(result, offset=offset, limit=limit, check=check)

    class Invalid:
        def __str__(self):
            pytest.fail("must not coerce arbitrary values")

    for row, code in (
        ((), "snapshot_invalid"),
        ((True,), "snapshot_denied"),
        ((Invalid(),), "snapshot_denied"),
        ((2**63,), "snapshot_invalid"),
        (("private\udfff",), "snapshot_invalid"),
        ((b"x" * 65537,), "snapshot_limit"),
    ):
        result = ReadResult(("private",), (row,))
        with _fails(code):
            format_page(result, offset=0, limit=1, check=check)
        with _fails(code):
            format_csv(result, check=check)
