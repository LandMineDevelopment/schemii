"""Immutable owner-only registration and reads across the --owners process cohort."""

from contextlib import ExitStack
from copy import copy
from dataclasses import replace
from functools import partial
from hashlib import sha256
from secrets import token_hex

from owner_grants import ACTOR
from owner_permits import FixtureOwner, refused

from schemii.common.auth.service import AuthService, PROVISION_CAPABILITY
from schemii.common.auth.sessions import WriteSession
from schemii.common.auth.store import FILE_FLAGS
from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.registry import BackendRegistry
from schemii.common.backends.results import Statement
from schemii.common.connections.directory import Directory
from schemii.common.connections.file_routes import FileRoutes
from schemii.common.connections.handoff import Handoffs, Intent
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.metadata.membership import MembershipLost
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
    routes = Routes(state.ledger, FixtureOwner(state))
    owner = copy(state.connections)
    owner.set_authority(auth)
    state.public = FileRoutes(routes, owner)
    state.publications = ExitStack()
    # All workers share the fixture container. Remove both live file runtimes
    # from the initiating registry and allow only the receiver to publish.
    caller = copy(owner)
    caller.backends = BackendRegistry(
        [replace(p, open=None, files=None) for p in owner.backends.immutable()]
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
    with api.deliver(action, dispatch), ui.use_operation(ACTOR, profile, Op.MODEL_READ) as target:
        return target.adapter.identity.resource.backend


def revoke(state, key):
    for members in ([], [ACTOR]):
        with state.file_auth.store.transaction(write=True) as tx:
            tx["roles"]["file_admin"]["user_ids"] = members
        refused(
            PermissionError, state.public.routes.consume, key, authorize(state.public)
        )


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
