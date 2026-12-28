"""Exercise retained grants across the independent --owners clients."""

from uuid import uuid4

from schemii.common.auth.service import AuthService
from schemii.common.auth.store import AuthStore, FILE_FLAGS
from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.results import Statement
from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID as POOL,
    PostgresConnectionUpdate,
)
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.query_executions.errors import ConsoleServiceError

ACTOR = "owner_fixture"
READS = dict(schemii=Op.CONSOLE_READ, schemoo=Op.MODEL_READ, schemer=Op.REPORT_READ)


def setup(state, private, managed):
    from schemii.schemii.console.repository import InMemoryConsoleRepository
    from schemii.schemii.console.service import ConsoleService
    from schemii.schemii.workspaces.store import InMemoryWorkspaceRepository
    from schemii.common.ai.targets import check_target

    auth = AuthService(
        state.metadata.connection_factory, enabled=True, setup_token=uuid4().hex
    )
    state.connections.set_authority(auth)
    with auth.store.transaction(write=True) as tx:
        tx["users"][ACTOR] = dict(
            id=ACTOR,
            username=ACTOR,
            display_name=ACTOR,
            disabled=False,
            is_admin=False,
            password_hash="unused",
        )
        grant = dict(
            owner_id=POOL,
            connection_id=managed,
            allow_authoring=True,
            **dict.fromkeys(FILE_FLAGS, False),
        )
        tx["roles"][ACTOR] = dict(
            id=ACTOR,
            name=ACTOR,
            user_ids=[ACTOR],
            connections=[grant],
            dashboards=[],
            capabilities=[*(p + ":access" for p in READS), "schemer:author"],
        )
    state.console = ConsoleService(
        repository=InMemoryConsoleRepository(),
        workspaces=InMemoryWorkspaceRepository(),
        backends=state.connections.backends,
        connection_access=state.connections.for_product("schemii"),
    )
    state.sources = (private, managed)
    state.retained = {}
    state.answers = {}
    state.raw = state.connections.for_product("schemii").check_operation(
        ACTOR, managed, Op.RAW_SESSION
    )
    for product, op in READS.items():
        access = state.connections.for_product(product)
        for key in state.sources:
            state.retained[product, key] = access.check_permissions(ACTOR, key, op)
            state.answers[product, key] = check_target(access, ACTOR, key)
            assert (
                state.answers[product, key].reference == state.retained[product, key][0]
            )
    state.page = open_page(state.console, managed)


def open_page(console, key):
    receipt = console.reserve_read_target(
        ACTOR,
        connection_id=key,
        database="conformance",
        namespace="public",
        console_id="con_" + uuid4().hex,
        statements=[Statement("SELECT id FROM notes ORDER BY id")],
        row_page_size=1,
    )
    console.run(ACTOR, receipt.id)
    (result,) = console.get(ACTOR, None, receipt.id).results
    first = console.page(ACTOR, None, receipt.id, result.id, None)
    assert first.rows == [[1]] and first.next_cursor
    return receipt.id, result.id, first.next_cursor


def edit(state, mode):
    store = AuthStore(state.metadata.connection_factory)

    class Rollback(Exception):
        pass

    def abort(*_):
        raise Rollback

    if mode == "rollback":
        # Fail after both grant and version SQL, immediately before commit.
        store.on_grant_change = abort
    try:
        with store.transaction(write=True) as tx:
            if mode == "replace":
                new_id = "owner_replacement"
                tx["roles"][new_id] = dict(tx["roles"].pop(ACTOR), id=new_id)
            else:
                tx["roles"][ACTOR]["user_ids"] = [ACTOR] if mode == "restore" else []
    except Rollback:
        assert mode == "rollback"
    else:
        assert mode != "rollback"


def verify_answers(state, stale):
    from schemii.common.ai.targets import assistant_grants, check_target, fingerprint
    from schemii.schemii.ai.source_decision import current_targets

    for product in READS:
        access = state.connections.for_product(product)
        visible = access.list(ACTOR)
        grants = assistant_grants(state.connections._auth, ACTOR, product, visible)
        for key in state.sources:
            original = state.answers[product, key]
            now = check_target(access, ACTOR, key)
            projected = state.connections.check_profile_operation(
                ACTOR, product, access.get(ACTOR, key), Op.AI_READ, grant=grants[key]
            )
            assert now == projected
            assert now.reference == original.reference
            assert (fingerprint(now) != fingerprint(original)) is stale
            if product == "schemii":
                assert (
                    original in current_targets(state.connections, ACTOR, [original])
                ) is not stale
                assert now in current_targets(state.connections, ACTOR, [now])
    try:
        state.connections.for_product("schemii").check_operation(
            ACTOR, state.sources[1], Op.RAW_SESSION, expected=state.raw
        )
    except ConnectionNotFoundError:
        assert stale
    else:
        assert not stale


def check(state, stale):
    verify_answers(state, stale)
    for (product, key), (binding, prior) in state.retained.items():
        access = state.connections.for_product(product)
        try:
            access.check_permissions(
                ACTOR, key, READS[product], expected=binding, expected_permissions=prior
            )
        except ConnectionNotFoundError:
            assert stale
        else:
            assert not stale
        _, current = access.check_permissions(ACTOR, key, READS[product])
        assert current.grant_revision == prior.grant_revision + (2 if stale else 0)
    if stale:
        try:
            state.console.page(ACTOR, None, *state.page)
        except ConsoleServiceError as exc:
            assert exc.code == "console_connection_revoked"
        else:
            raise AssertionError("stale retained page survived revoke and restore")
        open_page(state.console, state.sources[1])
        state.console.close()
        state.fresh = state.connections.for_product("schemii").check_permissions(
            ACTOR, state.sources[1], Op.CONSOLE_READ
        )[1]


def verify_replacement(state):
    access = state.connections.for_product("schemii")
    profile = state.sources[1]
    try:
        access.check_permissions(
            ACTOR, profile, Op.CONSOLE_READ, expected_permissions=state.fresh
        )
    except ConnectionNotFoundError:
        _, rights = access.check_permissions(ACTOR, profile, Op.CONSOLE_READ)
        assert rights.role_id != state.fresh.role_id
        assert rights.grant_revision == state.fresh.grant_revision + 1
    else:
        raise AssertionError("substituted role authorized a retained result")


def rename(state, key):
    for name in ("Updated", "Owners"):
        profile = state.connections.get(POOL, key)
        state.connections.update(
            POOL,
            key,
            PostgresConnectionUpdate(expected_revision=profile.revision, name=name),
        )


def verify_rename(state):
    key = state.sources[1]
    access = state.connections.for_product("schemii")
    old = state.retained["schemii", key][0]
    try:
        access.check_operation(ACTOR, key, Op.CONSOLE_READ, expected=old)
    except ConnectionNotFoundError:
        new = access.check_operation(ACTOR, key, Op.CONSOLE_READ)
        assert new.identity.revision == old.identity.revision + 2
    else:
        raise AssertionError("same name restored a stale profile")


def exercise_grants(owners, members, private, managed):
    reader, writer, restorer = [members[i % len(members)] for i in range(3)]
    owners.call([reader], setup, private, managed)
    owners.call([writer], edit, "rollback")
    owners.call([reader], check, False)
    owners.call([writer], edit, "remove")
    owners.call([restorer], edit, "restore")
    owners.call([reader], check, True)
    owners.call([writer], edit, "replace")
    owners.call([reader], verify_replacement)
    owners.call([writer], rename, managed)
    owners.call([reader], verify_rename)
    return dict(reader=reader, writer=writer, restorer=restorer)
