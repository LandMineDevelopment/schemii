"""PostgreSQL creation and migration fidelity through the registered dialect."""

from unittest import TestCase

from pglast import parse_sql

from schemii.common.backends.design import (
    DesignRelationship,
    DesignValidationError,
    DesignView,
    SchemiiDesignContent,
)
from testing.test_migration_sources import COLUMN, DIALECT, EMPTY, compare, table_design


def pair(first="index", second="index"):
    tables = []
    for n, (table, kind) in enumerate((("items", first), ("orders", second))):
        column = f"column_{n:032x}"
        entry = dict(
            id=f"table_{n:032x}",
            name=table,
            columns=[dict(id=column, name="value", dataType="integer", nullable=False)],
            checks=[
                dict(id=f"check_{n:032x}", name="positive", expression="value > 0")
            ],
        )
        item = dict(id=f"key_{n:032x}", name="by_value", columnIds=[column])
        if kind == "index":
            entry["indexes"] = [item]
        elif kind:
            entry["keys"] = [dict(item, kind=kind)]
        tables.append(entry)
    return SchemiiDesignContent.model_validate(dict(tables=tables))


class PostgreSQLGeneration(TestCase):
    def assert_refused(self, design, *names, live=EMPTY):
        saved = DIALECT.export_design(design, "json")
        with self.assertRaises(DesignValidationError) as refused:
            DIALECT.export_design(design, "sql")
        result = compare(design, live)
        self.assertEqual(result.remaining_step_count, 0)
        self.assertTrue(result.blockers)
        for name in names:
            self.assertIn(name, str(refused.exception))
            self.assertIn(name, result.blockers[0].message)
        self.assertEqual(DIALECT.export_design(design, "json"), saved)

    def test_schema_names_include_indexes_backing_primary_and_unique_keys(self):
        for first, second in (
            ("index", "index"),
            ("primary", "primary"),
            ("unique", "index"),
            ("index", "primary"),
        ):
            with self.subTest(first=first, second=second):
                design = pair(first, second)
                live = design.model_copy(update={"tables": design.tables[:1]})
                self.assert_refused(design, "items", "orders", "by_value", live=live)

        design = pair("index", None)
        design.tables[1].name = "by_value"
        self.assert_refused(design, "items", "by_value", "tables")
        design = pair("unique", None)
        design.views.append(
            DesignView(
                id="view_" + "a" * 32,
                name="by_value",
                kind="materialized_view",
                definition="SELECT 1 AS value",
            )
        )
        self.assert_refused(design, "items", "by_value", "views")

    def test_local_check_names_can_repeat_and_quoted_case_is_distinct(self):
        design = pair("index", "unique")
        design.tables[1].keys[0].name = "By_Value"
        sql = DIALECT.export_design(design, "sql")
        self.assertEqual(sql.count('CONSTRAINT "positive" CHECK'), 2)
        self.assertEqual(len(parse_sql(sql)), 3)
        result = compare(design)
        self.assertEqual(result.remaining_step_count, 3)
        self.assertFalse(result.blockers)

    def test_foreign_key_names_are_local_to_the_referencing_table(self):
        design = pair("primary", None)
        target = design.tables[0]
        for i, source in enumerate(design.tables):
            design.relationships.append(
                DesignRelationship(
                    id=f"fk_{i:032x}",
                    name="parent",
                    source_table_id=source.id,
                    source_column_ids=[source.columns[0].id],
                    target_table_id=target.id,
                    target_column_ids=[target.columns[0].id],
                )
            )
        sql = DIALECT.export_design(design, "sql")
        self.assertEqual(sql.count('ADD CONSTRAINT "parent" FOREIGN KEY'), 2)
        self.assertEqual(compare(design).remaining_step_count, 4)
        design.relationships[0].name = "positive"
        self.assert_refused(design, "items", "positive", "relationships", "checks")

    def test_columns_cannot_add_siblings_constraints_or_another_statement(self):
        for kind, default in (
            ("varchar(", None),
            ("integer NOT NULL", None),
            ("integer CONSTRAINT hidden", "1"),
            ("integer, extra text", None),
            ("integer) INHERITS (other", None),
            ("integer", "abs("),
            ("integer", "1 UNIQUE"),
            ("integer", "(SELECT 1)"),
            ("integer", "label"),
            ("integer", "1, extra integer"),
            ("integer", "1; SELECT 2"),
            ("integer", "1 --"),
            ("integer", "1\x00"),
        ):
            with self.subTest(kind=kind, default=default):
                design = table_design(kind, column={"defaultExpression": default})
                self.assert_refused(design, "items", "label")
                result = compare(design, table_design("integer"))
                self.assertTrue(result.blockers)
                self.assertEqual(result.remaining_step_count, 0)

    def test_expressions_stay_in_their_intended_position(self):
        for field, fragment in (
            ("expression", "label) INCLUDE (label"),
            ("expression", "label) WHERE (true"),
            ("predicate", "true; SELECT 1"),
        ):
            with self.subTest(field=field):
                index = dict(
                    id="index_" + "3" * 32, name="by_label", columnIds=[COLUMN]
                )
                index[field] = fragment
                self.assert_refused(table_design(indexes=[index]), "by_label")
        check = dict(
            id="check_" + "4" * 32, name="valid", expression="true), CHECK (false"
        )
        self.assert_refused(table_design(checks=[check]), "valid")

    def test_quoted_values_and_ordered_multi_key_expression_survive(self):
        design = table_design(
            column={"defaultExpression": "'Go; now'"},
            indexes=[
                dict(
                    id="index_" + "3" * 32,
                    name="by_label",
                    expression="lower(label) DESC NULLS LAST, label text_pattern_ops",
                    predicate="label <> '; -- /* $1'",
                )
            ],
        )
        sql = DIALECT.export_design(design, "sql")
        self.assertIn("DEFAULT 'Go; now'", sql)
        self.assertIn("DESC NULLS LAST, label text_pattern_ops", sql)
        self.assertEqual(len(parse_sql(sql)), 2)
        self.assertFalse(compare(design).blockers)
        self.assertFalse(compare(design, table_design()).blockers)

    def test_routine_bodies_materialized_views_and_renames(self):
        design = SchemiiDesignContent.model_validate(
            dict(
                functions=[
                    dict(
                        id="routine_" + "1" * 32,
                        definition="CREATE FUNCTION f() RETURNS int LANGUAGE sql AS $$ SELECT 1; SELECT 2; $$;",
                    ),
                    dict(
                        id="routine_" + "2" * 32,
                        definition="CREATE PROCEDURE p() LANGUAGE plpgsql AS $$ BEGIN NULL; END; $$;",
                    ),
                ],
                views=[
                    dict(
                        id="view_" + "3" * 32,
                        name="résumé",
                        kind="materialized_view",
                        definition="SELECT f() AS n",
                        populateOnCreate=False,
                    )
                ],
            )
        )
        sql = DIALECT.export_design(design, "sql", include_drops=True)
        self.assertEqual(len(parse_sql(sql)), 6)
        self.assertIn("WITH NO DATA;", sql)
        self.assertFalse(compare(design).blockers)
        self.assertFalse(compare(EMPTY, design).blockers)
        renamed = table_design()
        renamed.tables[0].name = "stock"
        renamed.tables[0].columns[0].name = "title"
        self.assertEqual(compare(renamed, table_design()).remaining_step_count, 2)

    def test_only_routine_bodies_can_bind_query_parameters(self):
        uid = "object_" + "1" * 32
        self.assert_refused(
            table_design("integer", column={"defaultExpression": "coalesce($1, 0)"}),
            "items",
        )
        for collection, name, sql in (
            ("types", "exact", "CREATE DOMAIN exact AS integer DEFAULT $1"),
            ("types", "scalar", "CREATE DOMAIN scalar AS integer CHECK (VALUE > $1)"),
            ("views", "saved", "SELECT $1::int AS value"),
            (
                "functions",
                "f",
                "CREATE FUNCTION f(i int DEFAULT $1) RETURNS int LANGUAGE SQL AS $$ SELECT $1; $$",
            ),
        ):
            with self.subTest(sql=sql):
                data = dict(id=uid, definition=sql)
                if collection == "views":
                    data.update(name=name, kind="view")
                self.assert_refused(
                    SchemiiDesignContent.model_validate({collection: [data]}), name
                )
        for body in ("RETURN $1", "AS $$ SELECT $1; $$", "BEGIN ATOMIC SELECT $1; END"):
            sql = f"CREATE FUNCTION f(i int) RETURNS int LANGUAGE sql {body}"
            design = SchemiiDesignContent.model_validate(
                {"functions": [dict(id=uid, definition=sql)]}
            )
            self.assertIn(body, DIALECT.export_design(design, "sql"))
            self.assertEqual(compare(design).remaining_step_count, 1)

    def test_routine_replacement_keeps_comments_and_requires_replace(self):
        def design(prefix, value):
            return SchemiiDesignContent.model_validate(
                {
                    "functions": [
                        dict(
                            id="routine_" + "1" * 32,
                            definition=f"{prefix} FUNCTION f() RETURNS int LANGUAGE sql AS $$ SELECT {value}; $$",
                        )
                    ]
                }
            )

        live = design("CREATE", 1)
        for prefix in (
            "/* résumé */ CREATE",
            "CREATE /* update */",
            "CREATE OR REPLACE",
        ):
            with self.subTest(prefix=prefix):
                desired = design(prefix, 2)
                self.assertIn(prefix, DIALECT.export_design(desired, "sql"))
                delta = compare(desired, live)
                self.assertFalse(delta.blockers)
                self.assertEqual(delta.remaining_step_count, 1)

    def test_rendered_statement_count_and_kind_must_match_the_design(self):
        # A caller can edit an in-memory source after its contract was derived.
        source = "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS $$ SELECT 1; $$"
        design = SchemiiDesignContent.model_validate(
            {"functions": [{"id": "routine_" + "1" * 32, "definition": source}]}
        )
        live = design.model_copy(deep=True)
        for invalid in (
            source + "; SELECT 2",
            "CREATE PROCEDURE f() LANGUAGE sql AS $$ SELECT 1; $$",
            "SELECT 1",
        ):
            with self.subTest(invalid=invalid):
                design.functions[0].definition = invalid
                self.assert_refused(design, "functions.f")
                self.assert_refused(design, "functions.f", live=live)

    def test_commented_terminators_cannot_join_neighboring_statements(self):
        design = SchemiiDesignContent(
            views=[
                DesignView(
                    id="view_" + "1" * 32,
                    name="first_view",
                    kind="view",
                    definition="SELECT 1 AS n -- end",
                ),
                DesignView(
                    id="view_" + "2" * 32,
                    name="next_view",
                    kind="view",
                    definition="SELECT 2 AS n",
                ),
            ]
        )
        self.assert_refused(design, "first_view")
        design.views.pop()
        self.assert_refused(design, "first_view")
        design.views[0].definition = "SELECT 1; SELECT 2"
        self.assert_refused(design, "first_view")
