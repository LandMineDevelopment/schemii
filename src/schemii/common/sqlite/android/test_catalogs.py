"""Paired owner and client catalog checks on a disposable SQLite schema."""

from contextlib import closing
from dataclasses import replace
import sqlite3
from unittest import TestCase

from schemii.common.backends import TargetIdentity, TargetResource
from schemii.common.backends.schema import ReadableSchema
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID

from ..catalog import SQLiteCatalog, _inspect
from ..codec import native_catalog, normalize, readable
from ..reader import ReadResult
from .catalogs import decode_catalog, decode_readable, encode_catalog, encode_readable
from .frames import ProtocolError, decode_frame, encode_frame


WORKING = TargetIdentity(
    TargetResource("sqlite", ("writable_" + "a" * 32,)),
    SCHEMII_CONNECTION_OWNER_ID,
    "work_" + "b" * 32,
    12,
    "working",
)
SNAPSHOT = TargetIdentity(
    TargetResource("sqlite", ("snapshot_" + "c" * 32,), 2**63 - 1),
    SCHEMII_CONNECTION_OWNER_ID,
    "sqlite_" + "d" * 32,
    7,
    "read_only",
)


def inspect(identity=WORKING, *, ddl=None):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(
            ddl
            or """
            CREATE TABLE parent(
                id INTEGER PRIMARY KEY,
                code TEXT COLLATE NOCASE NOT NULL UNIQUE,
                private_note TEXT DEFAULT 'sensitive'
            );
            CREATE TABLE child (
                parent_code TEXT REFERENCES parent(code),
                private_key INTEGER REFERENCES parent(id),
                recorded TIMESTAMP,
                untyped
            );
            CREATE VIEW concealed AS SELECT private_note FROM parent;
            CREATE TRIGGER parent AFTER INSERT ON parent BEGIN SELECT 1; END;
        """
        )

        def query(sql, args):
            cursor = db.execute(sql, args)
            return ReadResult(tuple(c[0] for c in cursor.description), tuple(cursor))

        return _inspect(identity, query)


class CatalogTests(TestCase):
    def test_implicit_long_parent_names_are_transmitted_once(self):
        name = "k" * 7100
        ddl = f'CREATE TABLE p("{name}" INTEGER PRIMARY KEY);' + "".join(
            f"CREATE TABLE child{i}(f INTEGER REFERENCES p);" for i in range(150)
        )
        projection = readable(inspect(ddl=ddl))
        packet = encode_frame(encode_readable(projection))
        self.assertEqual(packet.count(name.encode()), 1)
        self.assertEqual(len(projection.schema.relationships), 150)
        self.assertEqual(decode_readable(decode_frame(packet)), projection)

    def test_nullable_unique_and_reordered_nonnull_keys_survive(self):
        ddl = """
            CREATE TABLE p(a INTEGER NOT NULL, b INTEGER NOT NULL, c TEXT UNIQUE,
                           UNIQUE(a,b));
            CREATE TABLE t(x INTEGER, y INTEGER, z TEXT REFERENCES p(c),
                           FOREIGN KEY(x,y) REFERENCES p(b,a));
        """
        projection = readable(inspect(ddl=ddl))
        self.assertEqual(len(projection.schema.relationships), 2)
        self.assertEqual(decode_readable(encode_readable(projection)), projection)

    def test_inspection_round_trips_native_and_readable_facts(self):
        for identity in (WORKING, SNAPSHOT):
            catalog = inspect(identity)
            full = normalize(catalog)
            received = decode_catalog(decode_frame(encode_frame(encode_catalog(full))))
            self.assertEqual(received.identity, identity)
            self.assertEqual(received, full)
            self.assertEqual(native_catalog(received), catalog)
            result = readable(catalog)
            projected = decode_readable(
                decode_frame(encode_frame(encode_readable(result)))
            )
            self.assertEqual(projected.schema.identity, identity)
            self.assertEqual(projected, result)
            self.assertEqual(len(projected.schema.relationships), 2)
            parent = projected.schema.tables[0]
            self.assertEqual(parent.columns[1].collation_name, "NOCASE")
            assert parent.primary_key is not None
            self.assertEqual(parent.primary_key.columns, ("id",))
            self.assertEqual(parent.unique_constraints[0].columns, ("code",))
            self.assertEqual(projected.schema.tables[1].columns[2].family, "timestamp")

    def test_mask_excludes_hidden_columns_definitions_and_partial_keys(self):
        result = readable(inspect())
        allowed = frozenset(
            {("parent", "code"), ("child", "parent_code"), ("child", "recorded")}
        )
        projected = encode_frame(
            encode_readable(replace(result, allowed_columns=allowed))
        )
        for forbidden in (
            b"private_",
            b"sensitive",
            b"concealed",
            b"CREATE",
            b"evidence",
            b'"id"',
        ):
            self.assertNotIn(forbidden, projected)
        received = decode_readable(decode_frame(projected))
        self.assertEqual(received.allowed_columns, allowed)
        self.assertEqual(received.schema.fingerprint, result.schema.fingerprint)
        self.assertEqual(len(received.schema.relationships), 1)
        self.assertIsNone(received.schema.tables[0].primary_key)
        self.assertEqual(received.schema.tables[1].columns[1].ordinal, 3)
        self.assertEqual(received.schema.evidence, b"")
        empty = decode_readable(
            encode_readable(ReadableSchema(normalize(inspect()), frozenset()))
        )
        self.assertFalse(empty.schema.objects)
        with self.assertRaises(ProtocolError):
            encode_readable(
                ReadableSchema(result.schema, frozenset({("missing", "x")}))
            )

    def test_native_defaults_and_fingerprints_must_be_explicit_and_exact(self):
        full = normalize(inspect())
        doc = encode_catalog(full)
        for key in ("namespace", "fingerprint"):
            with self.assertRaises(ProtocolError):
                decode_catalog({k: value for k, value in doc.items() if k != key})
        table, *rest = doc["objects"]
        for changed in (
            dict(table, protected=1),
            dict(table, sql="sensitive"),
            dict(table, fingerprint="0" * 64),
            dict(table, nativeHandle="sensitive"),
            {k: value for k, value in table.items() if k != "fingerprint"},
        ):
            with self.assertRaises(ProtocolError) as caught:
                decode_catalog(dict(doc, objects=[changed, *rest]))
            self.assertNotIn("sensitive", str(caught.exception))
        with self.assertRaises(ProtocolError):
            encode_catalog(full.model_copy(update={"engine": "postgresql"}))

    def test_duplicate_native_names_rejected_even_with_valid_fingerprints(self):
        catalog = inspect()
        duplicate = SQLiteCatalog(
            version=1,
            identity=WORKING,
            objects=(*catalog.objects, catalog.objects[-1]),
            warnings=catalog.warnings,
        )
        wire = duplicate.model_dump(mode="json")
        wire["identity"] = encode_catalog(normalize(catalog))["identity"]
        with self.assertRaises(ProtocolError):
            decode_catalog(wire)

    def test_reject_malformed_binding_and_oversized_documents(self):
        catalog = inspect()
        for doc, decode in (
            (encode_readable(readable(catalog)), decode_readable),
            (encode_catalog(normalize(catalog)), decode_catalog),
        ):
            for changes in (
                dict(generation="1"),
                dict(profile=SNAPSHOT.profile_id),
                dict(revision=True),
                dict(revision="01"),
                dict(resource=":memory:"),
                dict(revision=str(2**63)),
                dict(backend="postgresql"),
            ):
                with self.assertRaises(ProtocolError):
                    decode(dict(doc, identity=dict(doc["identity"], **changes)))
            for invalid in (
                dict(doc, fingerprint="A" * 64),
                dict(doc, fingerprint="é" * 524288),
            ):
                with self.assertRaises(ProtocolError):
                    decode(invalid)

    def test_reject_ambiguous_or_unproven_readable_facts(self):
        doc = encode_readable(readable(inspect()))
        parent, child = doc["tables"]
        first, *others = parent["columns"]
        for change in (
            dict(first, ordinal=True),
            dict(first, family="array"),
            dict(first, collation="sensitive"),
            dict(first, nullable=0),
            dict(first, defaultExpression="sensitive"),
            dict(first, name="CODE"),
            dict(first, dataType="é" * 32769),
        ):
            with self.assertRaises(ProtocolError):
                decode_readable(
                    dict(doc, tables=[dict(parent, columns=[change, *others]), child])
                )
        for invalid in (
            dict(doc, tables=[parent, child, dict(child, name="CHILD")]),
            dict(doc, tables=[dict(parent, primaryKey=[3]), child]),
            dict(doc, tables=[dict(parent, uniqueKeys=[[2, 2]]), child]),
            dict(doc, tables=[dict(parent, uniqueKeys=[]), child]),
            dict(doc, relationships=[dict(doc["relationships"][0], target=False)]),
            dict(
                doc, relationships=[dict(doc["relationships"][0], targetColumns=[True])]
            ),
            dict(
                doc,
                relationships=[
                    dict(doc["relationships"][0], sourceColumns=["missing"])
                ],
            ),
            dict(doc, relationships=[dict(doc["relationships"][0], targetColumns=[])]),
            dict(doc, relationships=[doc["relationships"][0]] * 1000),
            dict(doc, allowedColumns=[["concealed", "private_note"]]),
        ):
            with self.assertRaises(ProtocolError):
                decode_readable(invalid)
