"""Run with ./start.sh --test-adapters --ddl, separately from the paired matrix."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

import psycopg
from psycopg import sql

import adapter_fixtures as inputs
from ddl_transfer import WORKSPACES, reopen
from working_claims import application, claim_settings
from working_reviews import stage

from schemii.common.backends import BackendUnavailableError, TargetOperation, registry
from schemii.common.backends.ddl import DDLDialect, DDLRequest
from schemii.common.backends.design import (
    DefinitionError,
    DesignValidationError,
    DesignView,
    SchemiiDesignContent,
)
from schemii.schemii.migrations.errors import MigrationServiceError
from schemii.schemii.migrations.planner import catalog_design
from schemii.schemii.migrations.repository import MigrationStorageUnavailableError, PostgresMigrationRepository
from schemii.schemii.migrations.review import verified_design

raises = TestCase().assertRaises
EMPTY, EXISTING = "A1.New", "A1.Live"
# This connection owns setup and independent observations only. The migration
# itself must go through a saved design, reviewed digest and execution worker.
SEED = """
CREATE TABLE public.decoy_only(id integer);
CREATE TABLE public.note_source(suffix text);
INSERT INTO public.note_source VALUES ('external');
CREATE TYPE public."z  Case" AS ENUM ('wrong');
CREATE DOMAIN public.a_phase AS public."z  Case";
CREATE TABLE public.items(id integer PRIMARY KEY, label text);
INSERT INTO public.items VALUES (99, 'untouched');
CREATE TABLE public.details(item_id integer);
CREATE INDEX by_item ON public.details(item_id);
CREATE FUNCTION public.marker() RETURNS text LANGUAGE sql AS $$SELECT 'decoy'::text$$;
CREATE FUNCTION public.touch() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RETURN NULL; END;$$;
CREATE VIEW public.z_up AS SELECT id FROM public.items;
CREATE VIEW public.a_down AS SELECT id FROM public.z_up;
CREATE TRIGGER edit INSTEAD OF UPDATE ON public.z_up FOR EACH ROW EXECUTE FUNCTION public.touch();

CREATE TABLE "A1.Live".items(id integer PRIMARY KEY);
INSERT INTO "A1.Live".items VALUES (7);
CREATE FUNCTION "A1.Live".marker() RETURNS text LANGUAGE sql AS $$SELECT 'old'::text$$;

CREATE TABLE ddl_refusal.unsafe(
    id integer CONSTRAINT one_id UNIQUE NULLS NOT DISTINCT,
    CONSTRAINT positive CHECK (id > 0) NO INHERIT
);
CREATE UNIQUE INDEX unique_id ON ddl_refusal.unsafe(id) NULLS NOT DISTINCT;

-- typdefault can cache an unqualified display name while public is visible.
SET LOCAL search_path TO public;
CREATE DOMAIN ddl_source.token AS text DEFAULT public.marker();
SET LOCAL search_path TO ddl_source, pg_temp;
CREATE TABLE pg_class(relname text);
CREATE VIEW local_names AS SELECT relname FROM ddl_source.pg_class;
CREATE TYPE "z  Case" AS ENUM ('draft', 'ready');
CREATE DOMAIN a_phase AS "z  Case";
CREATE TABLE items(id integer PRIMARY KEY, label text NOT NULL DEFAULT 'Hello');
CREATE TABLE details(
    item_id integer NOT NULL,
    phase a_phase,
    note token,
    original "z  Case",
    caption text DEFAULT 'Go; now',
    doubled integer GENERATED ALWAYS AS (item_id * 2) STORED,
    CONSTRAINT positive CHECK (item_id > 0),
    CONSTRAINT owner_item FOREIGN KEY (item_id) REFERENCES items(id) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX by_item ON details(item_id);
CREATE FUNCTION marker() RETURNS text LANGUAGE sql AS $$SELECT 'local'::text$$;
CREATE FUNCTION touch() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RETURN NEW; END;$$;
CREATE VIEW z_up AS SELECT id, label, marker() AS origin FROM items;
CREATE VIEW a_down AS SELECT z_up.id, z_up.origin, note_source.suffix
    FROM z_up CROSS JOIN public.note_source;
CREATE TRIGGER edit INSTEAD OF UPDATE ON z_up FOR EACH ROW EXECUTE FUNCTION touch();
CREATE TRIGGER audit BEFORE INSERT ON details FOR EACH ROW EXECUTE FUNCTION touch();
"""


def independent_facts(db, namespace):
    """Check actual bindings and behavior without the application's catalog projection."""
    schema = sql.Identifier(namespace)

    def rows(query):
        return db.execute(sql.SQL(query).format(schema)).fetchall()

    assert rows("SELECT id, label FROM {}.items") == [(7, "Hello")]
    assert rows("SELECT * FROM {}.a_down") == [(7, "local", "external")]
    assert rows("""INSERT INTO {}.details(item_id, phase, original) VALUES (7,'draft','ready')
                   RETURNING caption, doubled, note""") == [("Go; now", 14, "decoy")]
    # Check the actual bound OIDs, independently of the deparsed SQL.
    assert rows("""
        SELECT d.refobjid = '{0}.pg_class'::regclass
        FROM pg_catalog.pg_rewrite r JOIN pg_catalog.pg_depend d ON d.objid = r.oid
        WHERE r.ev_class = '{0}.local_names'::regclass AND d.classid = 'pg_rewrite'::regclass
          AND d.refclassid = 'pg_class'::regclass AND d.refobjsubid > 0
    """) == [(True,)]
    assert rows("""
        SELECT refobjid = 'public.marker()'::regprocedure FROM pg_catalog.pg_depend
        WHERE classid = 'pg_type'::regclass AND objid = '{}.token'::regtype
          AND refclassid = 'pg_proc'::regclass
    """) == [(True,)]
    assert db.execute(
        """
        SELECT c.relname, t.tgname, p.proname, p.pronamespace=n.oid
        FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid
        WHERE n.nspname=%s AND NOT t.tgisinternal ORDER BY c.relname
    """,
        (namespace,),
    ).fetchall() == [("details", "audit", "touch", True), ("z_up", "edit", "touch", True)]
    assert db.execute(
        """
        SELECT base.typname, base.typnamespace=n.oid, array_agg(e.enumlabel ORDER BY e.enumsortorder)
        FROM pg_catalog.pg_namespace n JOIN pg_catalog.pg_type d ON d.typnamespace=n.oid
        JOIN pg_catalog.pg_type base ON base.oid=d.typbasetype
        JOIN pg_catalog.pg_enum e ON e.enumtypid=base.oid
        WHERE n.nspname=%s AND d.typname='a_phase' GROUP BY base.typname, base.typnamespace, n.oid
    """,
        (namespace,),
    ).fetchall() == [("z  Case", True, ["draft", "ready"])]
    assert db.execute(
        """
        SELECT k.condeferrable, k.condeferred, c.relnamespace=n.oid, c.relname
        FROM pg_catalog.pg_namespace n JOIN pg_catalog.pg_constraint k ON k.connamespace=n.oid
        JOIN pg_catalog.pg_class c ON c.oid=k.confrelid
        WHERE n.nspname=%s AND k.conname='owner_item'
    """,
        (namespace,),
    ).fetchall() == [(True, True, True, "items")]
    assert db.execute(
        """
        SELECT indexname FROM pg_catalog.pg_indexes WHERE schemaname=%s AND tablename='details'
    """,
        (namespace,),
    ).fetchall() == [("by_item",)]


def negative_cases(dialect, session, catalog, live):
    """Use the fresh source catalog for every refusal, never dispatch rejected SQL."""

    def column(design, name):
        return next(c for t in design.tables for c in t.columns if c.name == name)

    for name, field, value in [
        ("original", "data_type", '"z  case"'),
        ("original", "data_type", '"z Case"'),
        ("id", "not_null_constraint_name", "id_present"),
        ("label", "default_expression", "'Hello'::varchar(2)"),
    ]:
        desired = live.model_copy(deep=True)
        setattr(column(desired, name), field, value)
        plan = session.plan_ddl(DDLRequest(catalog, live, desired))
        assert plan.steps or plan.blockers
        with raises(MigrationServiceError) as error:
            verified_design(plan, catalog, dialect)
        assert error.exception.code == "migration_result_mismatch"
    for change in ("collision", "varchar(", "abs(", "cycle"):
        desired = live.model_copy(deep=True)
        if change == "collision":
            next(t for t in desired.tables if t.indexes).indexes[0].name = "items_pkey"
        elif change == "cycle":
            next(v for v in desired.views if v.name == "z_up").definition = "SELECT id FROM a_down"
        elif change == "varchar(":
            column(desired, "label").data_type = change
        else:
            column(desired, "label").default_expression = change
        saved = dialect.export_design(desired, "json")
        with raises(DesignValidationError) as error:
            dialect.export_design(desired, "sql", namespace=catalog.namespace)
        plan = session.plan_ddl(DDLRequest(catalog, live, desired))
        assert not plan.steps and plan.blockers and plan.blockers[0].message
        assert error.exception.details["operation"] == "sql_export"
        assert error.exception.details["object"] == plan.blockers[0].object_path
        assert dialect.export_design(desired, "json") == saved
    serial = live.model_copy(deep=True)
    column(serial, "id").default_expression = "nextval('public.required'::regclass)"
    with raises(DesignValidationError) as error:
        dialect.export_design(serial, "sql", namespace=EMPTY)
    assert error.exception.details == {"object": "items.id", "operation": "sql_export"}
    assert "public.required" in dialect.export_design(serial, "json")


def capabilities():
    sqlite = registry.design_dialect({"engine": "sqlite", "version": 1})
    assert not isinstance(sqlite, DDLDialect)
    with raises(DefinitionError) as error:
        sqlite.export_design(SchemiiDesignContent(), "sql")
    assert error.exception.code == "invalid_document"
    assert not isinstance(registry.dialect("duckdb"), DDLDialect)
    with raises(BackendUnavailableError):
        registry.design_dialect({"engine": "duckdb", "version": 1})


def execute(request, plan):
    assert plan["applyCapable"] and plan["steps"] and plan["driftStatus"] == "none"
    path = f"/schemii/migration-plans/{plan['id']}/executions"
    receipt = request("POST", path, dict(reviewDigest=plan["reviewDigest"]), 202)
    deadline = monotonic() + 5
    while receipt["status"] in {"reserved", "applying"} or receipt["syncStatus"] == "pending":
        assert monotonic() < deadline
        sleep(0.02)
        receipt = request("GET", "/schemii/migration-executions/" + receipt["id"])
    print(
        json.dumps(
            {
                k: receipt[k]
                for k in (
                    "status",
                    "completedStepCount",
                    "commitOutcome",
                    "syncStatus",
                    "errorCode",
                )
            }
        ),
        file=sys.stderr,
        flush=True,
    )
    return receipt


def exercise(db, request, connections, actor, profile, timings):
    @contextmanager
    def review(namespace):
        with (
            connections.use_operation(actor, profile, TargetOperation.MIGRATION_REVIEW) as target,
            target.adapter.session(namespace) as session,
        ):
            yield target.adapter.dialect, session, session.inspect_catalog()

    def open_workspace(namespace):
        opened = request(
            "POST", WORKSPACES + "/postgres", dict(connectionId=profile, namespace=namespace), 201
        )
        return WORKSPACES + "/" + opened["workspace"]["id"], opened["design"]

    def save(path, revision, desired):
        update = dict(
            expectedDesignRevision=revision, content=desired.model_dump(mode="json", by_alias=True)
        )
        return request("PUT", path + "/design", update)["revision"]

    def plan(path):
        workspace = request("GET", path)
        design = request("GET", path + "/design")
        body = dict(
            expectedWorkspaceRevision=workspace["revision"],
            expectedDesignRevision=design["revision"],
        )
        return request("POST", path + "/migration-plans", body, 201)

    def converged(namespace, desired):
        with review(namespace) as (dialect, session, catalog):
            live, warnings, complete = catalog_design(catalog, desired)
            assert complete and not warnings
            again = session.plan_ddl(DDLRequest(catalog, live, desired))
            assert not again.steps and not again.blockers and not again.conversions
            verified_design(again, catalog, dialect)

    def decoys():
        with review("public") as (_, _, catalog):
            identities = db.execute("""
                SELECT 'relation', oid FROM pg_class WHERE relnamespace='public'::regnamespace
                UNION ALL SELECT 'type', oid FROM pg_type WHERE typnamespace='public'::regnamespace
                UNION ALL SELECT 'routine', oid FROM pg_proc WHERE pronamespace='public'::regnamespace
                UNION ALL SELECT 'trigger', oid FROM pg_trigger WHERE tgrelid='public.z_up'::regclass
                ORDER BY 1, 2
            """).fetchall()
            rows = db.execute("SELECT *, public.marker() FROM public.items").fetchall()
            assert rows == [(99, "untouched", "decoy")]
            return catalog.fingerprint, identities, rows

    with stage(timings, "source"):
        assert db.info.server_version >= 150000
        print(
            f"PostgreSQL server_version_num={db.info.server_version}", file=sys.stderr, flush=True
        )
        with db.transaction():
            db.execute(SEED)
        original = decoys()
        with review("ddl_source") as (dialect, session, source):
            template, warnings, complete = catalog_design(source)
            for warning in warnings:
                print(warning.code, warning.object_path, file=sys.stderr, flush=True)
            assert complete and not warnings
            assert len(template.triggers) == 2
            negative_cases(dialect, session, source, template)
        with review("ddl_refusal") as (dialect, _, unsupported):
            before = dialect.dump_schema(unsupported)
            with raises(DesignValidationError) as error:
                dialect.import_design(unsupported)
            details = error.exception.details
            assert details["operation"] == "import_design"
            assert details["catalogFingerprint"] == unsupported.fingerprint
            reasons = {i["objectName"]: i["reason"] for i in details["issues"]}
            for name, feature in (
                ("one_id", "NULLS NOT DISTINCT"),
                ("positive", "NO INHERIT"),
                ("unique_id", "NULLS NOT DISTINCT"),
            ):
                assert feature in reasons["ddl_refusal.unsafe." + name]
            assert dialect.dump_schema(unsupported) == before
        # PostgreSQL can remove a pg_catalog qualifier when deparsing. Never
        # rebind those references to same-named user objects on a later export.
        db.execute("""
            DROP TABLE ddl_refusal.unsafe;
            CREATE TYPE ddl_refusal.regrole AS ENUM ('local');
            CREATE TABLE ddl_refusal.roles(who pg_catalog.regrole);
            CREATE FUNCTION ddl_refusal.pg_backend_pid() RETURNS int
                LANGUAGE sql AS $$SELECT -1$$;
            CREATE VIEW ddl_refusal.pid AS SELECT pg_catalog.pg_backend_pid() AS system_pid;
            CREATE FUNCTION ddl_refusal.suppress_redundant_updates_trigger() RETURNS trigger
                LANGUAGE plpgsql AS $$BEGIN RETURN NEW; END;$$;
            CREATE TRIGGER skip_same BEFORE UPDATE ON ddl_refusal.roles
                FOR EACH ROW EXECUTE FUNCTION pg_catalog.suppress_redundant_updates_trigger();
        """)
        with review("ddl_refusal") as (dialect, _, collision):
            snapshot = dialect.dump_schema(collision)
            with raises(DesignValidationError) as error:
                dialect.import_design(dialect.load_schema(snapshot))
            reasons = {i["objectName"]: i["reason"] for i in error.exception.details["issues"]}
            assert "pg_catalog.regrole" in reasons["tables.roles.columns.who"]
            assert "pg_catalog.pg_backend_pid" in reasons["views.pid"]
            assert "pg_catalog.suppress_redundant_updates_trigger" in reasons["triggers.roles.skip_same"]
            assert dialect.dump_schema(collision) == snapshot

    def desired_from(baseline, destination):
        desired, warnings, complete = catalog_design(
            source, SchemiiDesignContent.model_validate(baseline)
        )
        assert complete and not warnings
        # Rebind this explicitly local read only. External references stay put.
        names = next(v for v in desired.views if v.name == "local_names")
        assert "ddl_source.pg_class" in names.definition
        names.definition = names.definition.replace(
            "ddl_source.pg_class", f'"{destination}".pg_class'
        )
        label = next(c for t in desired.tables for c in t.columns if c.name == "label")
        label.default_expression = "'Hello'"
        return desired

    with stage(timings, "export"):
        path, initial = open_workspace(EMPTY)
        assert not initial["content"]["tables"]
        desired = desired_from(initial["content"], EMPTY)
        revision = save(path, initial["revision"], desired)
        reopen(request, path, revision)
        body = dict(expectedDesignRevision=revision)
        script = request("POST", path + "/design/exports", body)["content"]
        db.execute("SET search_path TO public")
        db.execute(script)
        assert db.execute("SHOW search_path").fetchone() == ("public",)
        db.execute('INSERT INTO "A1.New".items(id) VALUES (7)')
        independent_facts(db, EMPTY)
        converged(EMPTY, desired)
        # An outside dependent must block the entire destructive recreation.
        db.execute('CREATE VIEW ddl_refusal.keep AS SELECT id FROM "A1.New".items')
        body["includeDropStatements"] = True
        recreate = request("POST", path + "/design/exports", body)["content"]
        with raises(psycopg.errors.DependentObjectsStillExist):
            db.execute(recreate)
        db.execute("ROLLBACK")
        assert db.execute("SELECT * FROM ddl_refusal.keep").fetchall() == [(7,)]
        converged(EMPTY, desired)
        assert decoys() == original

    with stage(timings, "rollback"):
        path, initial = open_workspace(EXISTING)
        desired = desired_from(initial["content"], EXISTING)
        bad = desired.model_copy(deep=True)
        bad.views.append(
            DesignView(
                id="view_" + "0" * 32,
                name="missing",
                kind="view",
                definition="SELECT id FROM decoy_only",
            )
        )
        revision = save(path, initial["revision"], bad)
        rejected = plan(path)
        receipt = execute(request, rejected)
        assert receipt["status"] == "failed" and receipt["commitOutcome"] == "rolled_back"
        assert receipt["errorCode"] == "postgres_migration_failed"
        assert receipt["completedStepCount"] > 0
        assert rejected["steps"][receipt["completedStepCount"]]["objectPath"] == "views.missing"
        with review(EXISTING) as (_, _, catalog):
            assert catalog.fingerprint == rejected["catalogFingerprint"]
        assert db.execute('SELECT * FROM "A1.Live".items').fetchall() == [(7,)]
        assert decoys() == original

    with stage(timings, "migration"):
        save(path, revision, desired)
        approved = plan(path)
        receipt = execute(request, approved)
        assert receipt["status"] == receipt["syncStatus"] == "succeeded"
        assert receipt["commitOutcome"] == "committed"
        assert receipt["completedStepCount"] == len(approved["steps"])
        independent_facts(db, EXISTING)
    with stage(timings, "convergence"):
        converged(EXISTING, desired)
        again = plan(path)
        assert again["complete"] and again["driftStatus"] == "none"
        assert not again["steps"] and not again["blockingDifferences"]
        assert decoys() == original
        before = request("GET", path + "/design/snapshot")
        alter = 'ALTER TABLE "A1.Live".items ALTER COLUMN label SET DEFAULT '
        db.execute(alter + "'First'")

        def adoption():
            review = plan(path)
            assert not review["applyCapable"] and not review["steps"]
            change = review["adoption"]
            assert change["namespace"] == EXISTING and change["connectionId"] == profile
            assert change["designChanges"] == change["baselineChanges"]
            endpoint = "/schemii/migration-plans/" + review["id"] + "/adoptions"
            body = dict(expectedDesignRevision=review["designRevision"],
                        reviewDigest=review["reviewDigest"], confirmExternalChanges=True)
            return partial(request, "POST", endpoint, body), review

        adopt, _ = adoption()
        with ThreadPoolExecutor(1) as pool:
            with db.transaction():
                db.execute('LOCK TABLE "A1.Live".items IN ACCESS EXCLUSIVE MODE')
                waiting = pool.submit(adopt, 409)
                deadline = monotonic() + 3
                while not db.execute("""SELECT 1 FROM pg_locks WHERE NOT granted
                        AND relation='"A1.Live".items'::regclass AND mode='AccessShareLock'""").fetchone():
                    assert not waiting.done() and monotonic() < deadline
                    sleep(0.01)
                db.execute(alter + "'Second'")
            assert waiting.result()["error"]["code"] == "catalog_changed"
        assert request("GET", path + "/design/snapshot") == before
        adopt, reviewed = adoption()
        witness = """SELECT d.oid,d.xmin,pg_get_expr(d.adbin,d.adrelid),i.xmin,i.*
                     FROM pg_attrdef d JOIN "A1.Live".items i ON d.adrelid=i.tableoid"""
        untouched = db.execute(witness).fetchall()
        with patch.object(PostgresMigrationRepository, "_insert_baseline", side_effect=MigrationStorageUnavailableError()):
            assert adopt(503)["error"]["code"] == "migration_metadata_unavailable"
        assert request("GET", path + "/design/snapshot") == before
        saved = adopt(201)
        assert untouched and db.execute(witness).fetchall() == untouched
        snapshot = request("GET", path + "/design/snapshot")
        baseline = snapshot["history"]["baseline"]
        assert baseline["revision"] == saved["baselineRevision"] == reviewed["baselineRevision"] + 1
        assert snapshot["design"]["revision"] == reviewed["designRevision"] + 1
        assert baseline["fingerprint"] == saved["designFingerprint"] == snapshot["design"]["fingerprint"]
        table = next(t for t in snapshot["design"]["content"]["tables"] if t["name"] == "items")
        assert table["columns"][1]["defaultExpression"] == untouched[0][2] == "'Second'::text"
        final = plan(path)
        assert final["catalogFingerprint"] == reviewed["catalogFingerprint"] and decoys() == original
        assert final["complete"] and final["driftStatus"] == "none" and not final["steps"] and not final["adoption"]


def check(api, origin, timings):
    with stage(timings, "capabilities"):
        capabilities()
    with claim_settings() as (env, root, login), application(origin, env) as (admin, user, _):
        user.portal = admin.portal
        inputs.setup_admin(api, admin, root)
        password = Path("/run/logins").read_text().splitlines()[0]
        target = dict(
            name="DDL",
            host="127.0.0.1",
            database="conformance",
            username="writer",
            password=password,
            sslMode="disable",
        )
        profile = api(admin, "POST", "/admin/schemii-connections", target, 201)
        account = dict(**login, display_name="Author", **inputs.access(profile, managed=False))
        actor = api(admin, "POST", "/admin/accounts", account, 201)["id"]
        request = partial(api, user)
        request("POST", "/auth/login", login)
        connections = admin.app.state.services.connections.for_product("schemii")
        with psycopg.connect(
            host="127.0.0.1",
            port=5432,
            dbname="conformance",
            user="writer",
            password=password,
            sslmode="disable",
            autocommit=True,
        ) as db:
            exercise(db, request, connections, actor, profile["id"], timings)
