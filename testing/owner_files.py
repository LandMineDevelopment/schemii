"""Immutable owner-only registration and reads across the --owners process cohort."""

from contextlib import ExitStack
from copy import copy
from dataclasses import replace
from functools import partial
from hashlib import sha256
from secrets import token_hex
from time import time
from types import SimpleNamespace

from owner_grants import ACTOR
from owner_permits import FixtureOwner, refused

from schemii.common.admin_config import AdminConfig
from schemii.common.auth.service import AuthService, PROVISION_CAPABILITY
from schemii.common.auth.sessions import WriteSession
from schemii.common.auth.store import FILE_FLAGS
from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.placement import Locality
from schemii.common.backends.registry import BackendRegistry
from schemii.common.backends.results import Statement
from schemii.common.connections.directory import Directory
from schemii.common.connections.file_routes import FileRoutes
from schemii.common.connections.handoff import Handoffs, Intent
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.errors import MetadataCapacityError
from schemii.common.metadata.capacity import control_factory
from schemii.common.metadata.membership import Membership, MembershipLost
from schemii.common.metadata.routing import ReservationConflict, Routes
from schemii.product_placement import resolve


def setup(state):
    state.ledger.renew(state.member)
    auth = AuthService(
        state.metadata.connection_factory, enabled=True, setup_token=token_hex()
    )
    token = token_hex()
    with state.metadata.connection_factory() as db:
        db.execute(
            """INSERT INTO metadata.auth_sessions VALUES
            (%s,%s,extract(epoch FROM clock_timestamp())+120)""",
            (sha256(token.encode()).hexdigest(), ACTOR),
        )
    state.file_token = token
    state.file_auth = auth
    state.file_session = WriteSession(auth, token)
    state.file_control = control_factory(state.metadata.serving.config, "control")
    membership = Membership(
        state.file_control, state.ledger.contract, ordinary=state.metadata.connection_factory
    )
    routes = Routes(membership, FixtureOwner(state))
    owner = copy(state.connections)
    owner.set_authority(auth)
    state.public = FileRoutes(routes, owner)
    state.publications = ExitStack()
    # All workers share the fixture container. Remove both live file runtimes
    # from the initiating registry and allow only the receiver to publish.
    caller = copy(owner)
    caller.backends = BackendRegistry(
        [replace(p, open=None, files=None) for p in owner.backends.for_locality(Locality.IMMUTABLE)]
    )
    state.remote = FileRoutes(routes, caller)
    owner.directory = Directory(routes, owner)
    caller.directory = Directory(routes, caller)
    state.picker = Handoffs(caller.directory, partial(resolve, caller))
    state.preview = Handoffs(owner.directory, partial(resolve, owner))


def publish(state):
    with state.file_auth.store.transaction(write=True) as tx:
        tx["roles"]["file_admin"] = dict(
            id="file_admin",
            name="File fixture",
            user_ids=[ACTOR],
            connections=[],
            dashboards=[],
            capabilities=[PROVISION_CAPABILITY, "schemii:access", "schemoo:access"],
        )
    visible = state.publications.enter_context(state.public.publications.serving())
    assert len(visible) >= 2 and visible == state.public.publications.refresh()
    state.ledger.renew(state.member)
    return state.member


def authorize(api):
    return lambda cursor, operation, *, locked: api.place(
        cursor, ACTOR, operation, locked=locked
    )


def reserve(state, backend, profile=None):
    state.ledger.renew(state.member)
    remote = state.remote
    if profile:
        operation = remote.issue_read(ACTOR, "schemii", profile, Op.CONSOLE_READ)
    else:
        selected = next(
            entry
            for _, entry in remote.available(ACTOR)
            if entry.backend == backend
            and (backend != "sqlite" or entry.info.label == "Notes")
        )
        operation = remote.issue_registration(ACTOR, selected)
    key = remote.routes.reserve(operation, authorize(remote))
    return key, remote.routes.resolve(key, authorize(remote))


def consume(state, key, register):
    state.ledger.renew(state.member)
    api = state.public
    dispatch = api.routes.consume(key, authorize(api))
    refused(ReservationConflict, api.routes.consume, key, authorize(api))
    if register:
        result = api.register(dispatch, state.file_session)
        with state.file_auth.store.transaction(write=True) as tx:
            tx["roles"]["file_admin"]["connections"].append(
                dict(
                    connection_id=result.id,
                    owner_id=SCHEMII_CONNECTION_OWNER_ID,
                    allow_authoring=True,
                    **{flag: flag == "allow_analytics" for flag in FILE_FLAGS},
                )
            )
        return result.id
    with (
        api.read(dispatch, state.file_session) as target,
        target.adapter.session("main") as db,
    ):
        (result,) = db.execute((Statement("SELECT title FROM notes WHERE id=2"),))
        assert result.rows == (("Café",),)
    return target.binding.identity.resource.backend


def choose(state, profile):
    state.ledger.renew(state.member)
    api = state.picker
    ui = api.directory.connections.for_product("schemoo")
    visible = ui.get(ACTOR, profile)
    assert api.directory.offers([visible])[profile]
    operation = api.issue(ACTOR, state.file_session, Intent("model.catalog", profile, "main"))
    return api.directory.routes.reserve(
        operation, lambda cursor, key, *, locked: api.place(
            cursor, ACTOR, key, locked=locked, session=state.file_session
        ),
    )


def accept(state, key):
    state.ledger.renew(state.member)
    api = state.preview
    dispatch = api.directory.routes.consume(
        key, lambda cursor, op, *, locked: api.place(
            cursor, ACTOR, op, locked=locked, session=state.file_session
        ),
    )
    action = api.receive(state.file_session, dispatch)
    refused(ReservationConflict, api.receive, state.file_session, dispatch)
    ui = api.directory.connections.for_product("schemoo")
    profile = action.plan.binding.identity.profile_id
    with state.file_control(), state.file_control():
        refused(MetadataCapacityError, state.file_control)
        with api.deliver(action, dispatch), ui.use_operation(ACTOR, profile, Op.MODEL_READ) as target:
            return target.adapter.identity.resource.backend


def reports(state, profile):
    """The chosen source must also serve the complete author and shared contexts."""
    from schemii.schemer.dashboard_store import PostgresDashboardRepository
    from schemii.schemer.routes import dashboard_context
    from schemii.schemoo.catalog import ModelCatalogs
    from schemii.schemoo.store import PostgresModelRepository

    state.ledger.renew(state.member)
    factory = state.metadata.connection_factory
    services = SimpleNamespace(
        admin_config=AdminConfig(),
        connections=state.public.connections,
        console=None,
        model_catalogs=ModelCatalogs(),
        models=PostgresModelRepository(factory),
        dashboards=PostgresDashboardRepository(factory),
    )
    db = services.connections.get(SCHEMII_CONNECTION_OWNER_ID, profile).database
    model = services.models.create(
        ACTOR,
        dict(name="Notes", connection_id=profile, database=db, namespace="main"),
        connection_owner_id=SCHEMII_CONNECTION_OWNER_ID,
    )
    saved = services.dashboards.create(
        ACTOR, dict(name="Notes", model_id=model.id, model_revision=model.revision)
    )
    auth, viewer, token = state.file_auth, "report_reader", token_hex()
    with auth.store.transaction(write=True) as tx:
        grant = next(g for g in tx["roles"]["file_admin"]["connections"] if g["connection_id"] == profile)
        for role, ai in (("author_a", False), ("author_b", True)):
            tx["roles"][role] = dict(
                id=role,
                name=role,
                user_ids=[ACTOR],
                capabilities=["schemer:access", "schemer:author"],
                connections=[dict(grant, allow_ai=ai)],
                dashboards=[],
            )
        tx["users"][viewer] = dict(
            id=viewer,
            username=viewer,
            display_name=viewer,
            disabled=False,
            is_admin=False,
            password_hash="unused",
        )
        tx["sessions"][sha256(token.encode()).hexdigest()] = dict(user_id=viewer, expires_at=time() + 120)
        tx["roles"][viewer] = dict(
            id=viewer,
            name=viewer,
            user_ids=[viewer],
            capabilities=["schemer:access"],
            connections=[dict(grant, allow_authoring=False)],
            dashboards=[
                dict(
                    dashboard_id=saved.id,
                    owner_id=ACTOR,
                    connection_id=profile,
                    connection_owner_id=SCHEMII_CONNECTION_OWNER_ID,
                    can_export=False,
                    can_drill=False,
                )
            ],
        )
    client, api = state.picker, state.preview
    app = SimpleNamespace(state=SimpleNamespace(services=services, auth=auth))
    with client.directory.routes.transaction() as cursor:
        for purpose, verb, suffix in (
            ("replace", "PUT", ""),
            ("patch", "PATCH", ""),
            ("duplicate", "POST", "/duplicate"),
            ("layout", "PUT", "/layout"),
            ("explore", "PUT", "/explore"),
        ):
            action = client.resolve(cursor, ACTOR, state.file_session, Intent("model." + purpose, model.id))
            assert (action.method, action.path) == (verb, f"/api/v1/schemoo/models/{model.id}{suffix}")
            assert action.revisions == (model.id, model.revision)
        tile = Intent("tile.plan", saved.id, "orders.by-day é%")
        action = client.resolve(cursor, ACTOR, state.file_session, tile)
        assert action.path.endswith("/tiles/orders.by-day é%/plan")
        for item in ("..", "other/tiles", "x" * 101):
            refused(PermissionError, client.resolve, cursor, ACTOR, state.file_session, replace(tile, item=item))

    def authorize_at(member, actor, session):
        return lambda c, op, *, locked: member.place(c, actor, op, locked=locked, session=session)

    for actor, cookie, role in ((ACTOR, state.file_token, "author_b"), (viewer, token, viewer)):
        session = WriteSession(auth, cookie)
        op = client.issue(actor, session, Intent("dashboard.context", saved.id))
        key = client.directory.routes.reserve(op, authorize_at(client, actor, session))
        dispatch = api.directory.routes.consume(key, authorize_at(api, actor, session))
        action = api.receive(session, dispatch)
        assert (
            action.plan.role_id == role
            and action.method == "GET"
            and action.query == b"includeDashboard=true"
        )
        request = SimpleNamespace(app=app, cookies={"schemii_session": cookie})
        with api.deliver(action, dispatch):
            response = dashboard_context(
                saved.id, request, SimpleNamespace(user_id=actor), include_dashboard=True
            )
        assert response["dashboard"].id == saved.id and bool(response["catalog"]) == (actor == ACTOR)
        if actor == ACTOR:
            assert 0 < response["maximumTiles"] <= services.admin_config.console.maximum_statements_per_run
        else:
            assert "maximumTiles" not in response
    auth.logout(token)


def revoke(state, key):
    for members in ([], [ACTOR]):
        with state.file_auth.store.transaction(write=True) as tx:
            tx["roles"]["file_admin"]["user_ids"] = members
        refused(PermissionError, state.public.routes.consume, key, authorize(state.public))


def change_generation(state, profile, key):
    # Simulate a newer publication. The profile itself must remain immutable.
    with state.metadata.connection_factory() as db:
        assert (
            db.execute(
                """
            UPDATE metadata.immutable_sources f SET generation=f.generation+1
            FROM metadata.postgres_connections c
            WHERE c.id=%s AND c.snapshot_id=f.resource_id
              AND c.backend=f.backend AND c.generation=f.generation
        """,
                (profile,),
            ).rowcount
            == 1
        )
    # Re-probing the older physical copy cannot resurrect it.
    state.public.publications.refresh()
    refused(MembershipLost, state.public.routes.consume, key, authorize(state.public))
    refused(
        MembershipLost,
        state.remote.issue_read,
        ACTOR,
        "schemii",
        profile,
        Op.CONSOLE_READ,
    )


def retire(state, key):
    state.publications.close()
    refused(MembershipLost, state.public.routes.consume, key, authorize(state.public))
    assert not state.remote.available(ACTOR)


def close(state):
    state.publications.close()
    state.file_auth.logout(state.file_token)
    state.remote.connections.backends.close()
    state.file_control.close()


def exercise_files(owners, members):
    caller, owner = members[0], members[-1]
    nodes = tuple(dict.fromkeys((caller, owner)))
    owners.call(nodes, setup)

    def run(worker, command, *args):
        return owners.call([worker], command, *args)[worker]

    def issue(backend, profile=None):
        key, choice = run(caller, reserve, backend, profile)
        assert choice == expected
        return key

    try:
        expected = run(owner, publish)
        profiles = {}
        for backend in ("sqlite", "duckdb"):
            key = issue(backend)
            profile = profiles[backend] = run(owner, consume, key, True)
            assert run(owner, consume, issue(backend, profile), False) == backend
            assert run(owner, accept, run(caller, choose, profile)) == backend
        run(owner, reports, profiles["sqlite"])
        alias = run(owner, consume, issue("duckdb"), True)
        assert alias != profiles["duckdb"]
        run(owner, revoke, issue("duckdb", alias))
        run(
            owner,
            change_generation,
            profiles["sqlite"],
            issue("sqlite", profiles["sqlite"]),
        )
        assert run(owner, consume, issue("duckdb", alias), False) == "duckdb"
        run(owner, retire, issue("duckdb", alias))
        return dict(caller=caller, owner=owner, verified=list(profiles))
    finally:
        owners.call(nodes, close)
