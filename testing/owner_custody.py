"""Exclusive custody using the real --owners writable inventory and durable claims."""

from contextlib import ExitStack, closing
from dataclasses import replace
from secrets import token_hex
from types import SimpleNamespace
from uuid import uuid4

import owner_files
from owner_grants import ACTOR
from owner_permits import FixtureOwner, permits, refused

from schemii.common.admin_config import AdminConfig
from schemii.common.auth.store import FILE_FLAGS
from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.files import WorkingError, WritableInfo
from schemii.common.backends.placement import SessionTrait
from schemii.common.backends.registry import BackendRegistry
from schemii.common.backends.results import RowPatch
from schemii.common.backends.working import AndroidFile, AndroidObject, StoreImage, WorkingFile
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store_routes import StoreRoutes
from schemii.common.metadata import create_metadata_repositories
from schemii.common.metadata.custody import Custody, FencingProof
from schemii.common.metadata.membership import MemberIdentity, MembershipLost
from schemii.common.metadata.routing import Routes
from schemii.schemii.console.working_service import WorkingOutcomes
from schemii.schemii.working_claims import (
    Receipt,
    ReservationBusy,
    WorkingClaim,
    require_clear,
)


def setup(state):
    owner_files.setup(state)
    state.resources = ExitStack()
    state.custody = Custody(state.public.routes, require_clear)
    state.caller = StoreRoutes(state.public.routes, state.public.connections)


def start(state, authority, previous=None, saved=None):
    state.ledger.renew(state.member)
    stack = state.resources
    registry = stack.enter_context(
        closing(BackendRegistry.from_config(AdminConfig(), serving=True))
    )
    metadata = stack.enter_context(
        closing(create_metadata_repositories(state.env, limit_event_retention_days=1))
    )
    service = ConnectionService(
        metadata.connections,
        (),
        backends=registry,
        permits=permits(state),
        target_policy=metadata.target_policy,
    )
    service.set_authority(state.file_auth)
    if saved is None:
        entry = next(
            item
            for item in service.working.list_available(ACTOR)
            if item.label == "Actions"
        )
        profiles = [
            service.working.register(ACTOR, entry.writable_id) for _ in range(2)
        ]
        with state.file_auth.store.transaction(write=True) as tx:
            grants = tx["roles"]["file_admin"]["connections"]
            for profile in profiles:
                flags = dict.fromkeys(FILE_FLAGS, False)
                flags.update(
                    allow_row_updates=True,
                    allow_import=True,
                    allow_schema_changes=True,
                    allow_schema_apply=True,
                )
                grants.append(
                    dict(
                        connection_id=profile.id,
                        owner_id=SCHEMII_CONNECTION_OWNER_ID,
                        allow_authoring=True,
                        **flags,
                    )
                )
        saved = [(item.id, item.revision) for item in profiles]
    profile = metadata.connections.resolve_file(saved[0][0]).public_profile()
    provider = registry.for_profile(profile)
    assert state.custody.lookup(authority) == (
        (previous, "detached") if previous else None
    )
    state.holder = holder = state.custody.attach(authority, provider, previous=previous)
    assert state.custody.lookup(authority) == (holder.stamp, "serving")
    with state.metadata.connection_factory() as db:
        info = db.execute(
            "SELECT public_label FROM metadata.store_resources WHERE authority=%s AND writable_id=%s",
            (authority, profile.database),
        ).fetchone()
        assert info == {"public_label": "Actions"}
    service.custodians = (holder,)
    state.receiver = StoreRoutes(state.public.routes, service)
    return holder.stamp, saved


def compete(state):
    assert (
        refused(
            WorkingError, BackendRegistry.from_config, AdminConfig(), serving=True
        ).code
        == "working_busy"
    )


def authorize(state, api):
    return lambda cursor, op, *, locked: api.place(
        cursor, ACTOR, op, session=state.file_session, locked=locked
    )


def issue(state, profile, owner, action=Op.UPDATE_ROW, traits=()):
    state.ledger.renew(state.member)
    api = state.caller
    op = api.issue(
        ACTOR, state.file_session, "schemii", profile, action, traits=frozenset(traits)
    )
    check = authorize(state, api)
    key = api.routes.reserve(op, check)
    assert api.routes.resolve(key, check) == owner
    return key


def blocked(state, key):
    api = state.caller
    refused(MembershipLost, api.routes.resolve, key, authorize(state, api))


def save(state, key, profile):
    api = state.receiver
    dispatch = api.routes.consume(key, authorize(state, api))
    binding = api.connections.for_product("schemii").check_outcome(
        ACTOR,
        profile[0],
        expected_revision=profile[1],
        write_session=state.file_session,
    )

    def update(claim):
        with (
            api.open(dispatch, state.file_session, write=claim) as target,
            target.adapter.session("main") as db,
        ):
            source = db.row("parts", "3")
            assert source.result.rows == ((3, "élan"),)
            changed = db.update_row(
                RowPatch(
                    "parts",
                    "3",
                    source.schema_fingerprint,
                    source.row_digest,
                    {"title": ("text", "new")},
                )
            )
            assert changed.row.result.rows == ((3, "new"),)

    outcomes = WorkingOutcomes(state.metadata.connection_factory)
    operation = uuid4()
    assert outcomes.save(binding, operation, b"custody", update) == "committed"
    with state.metadata.connection_factory() as db:
        row = db.execute(
            """SELECT storage_authority,custody_generation
            FROM schemii.working_outcomes WHERE operation_id=%s""",
            (operation,),
        ).fetchone()
        assert row == dict(
            storage_authority=state.holder.stamp.authority,
            custody_generation=state.holder.stamp.generation,
        )
    return operation


def verify_status(state, profile, operation):
    binding = state.caller.connections.for_product("schemii").check_outcome(
        ACTOR,
        profile[0],
        expected_revision=profile[1],
        write_session=state.file_session,
    )
    assert (
        WorkingOutcomes(state.metadata.connection_factory).status(binding, operation)
        == "committed"
    )


def claim(state, profile, pin):
    binding = state.receiver.connections.for_product("schemii").check_outcome(
        ACTOR,
        profile[0],
        expected_revision=profile[1],
        write_session=state.file_session,
    )
    receipt = Receipt(binding, uuid4(), Op.UPDATE_ROW, None, None)
    writer = WorkingClaim(
        state.metadata.connection_factory, receipt, bytes(32), None, None
    )
    writer.reserve(binding, Op.UPDATE_ROW, pin.file, custody=pin)
    return writer


def release(state, saved):
    holder = state.holder
    resource = holder.provider.identity_for(
        state.metadata.connections.resolve_file(saved[0][0])
    ).resource
    with state.file_control(), state.file_control(), holder.use(resource):
        pass
    with holder.use(resource) as pin:
        writer = claim(state, saved[0], pin)
        refused(ReservationBusy, claim, state, saved[1], pin)
        refused(MembershipLost, holder.detach)
        with holder.control.routes.transaction() as cursor:
            pin.pin(cursor, pin.file)
            refused(MembershipLost, pin.pin, cursor, pin.file, existing=False)
    assert refused(WorkingError, holder.detach).code == "working_uncertain"
    assert state.custody.lookup(holder.stamp.authority) == (holder.stamp, "draining")
    # This fixture has not opened a database or dispatched a statement.
    writer.rolled_back()
    assert writer.finish("rolled_back") == "rolled_back"
    writer.close()
    holder.detach()
    state.resources.close()


def backup(state, authority, previous, saved):
    error = refused(WorkingError, start, state, authority, previous, saved)
    assert error.code == "working_backup_required"


def simulated_image(file):
    return StoreImage(((WritableInfo(file.resource, "Fixture"), file),), token_hex(32))


def missing_owner(state):
    """Simulated second volume. A retired member alone is never a fencing proof."""
    owner = state.ledger.join(MemberIdentity(uuid4(), uuid4(), ("api", "custody")))
    state.ledger.activate(owner)
    control = Custody(Routes(state.ledger, FixtureOwner(state, owner)), require_clear)
    file = WorkingFile(token_hex(32), "writable_" + uuid4().hex, 1, 5, token_hex(16))
    image = simulated_image(file)
    provider = replace(
        state.holder.provider,
        files=SimpleNamespace(
            inspect_store=lambda **kwargs: image, detach_store=lambda: None
        ),
    )
    holder = control.attach(uuid4(), provider)
    stamp = holder.stamp
    refused(MembershipLost, state.custody.attach, uuid4(), provider)
    for clone in (
        replace(file, store=token_hex(32), inode=6),
        replace(file, store=token_hex(32), resource="writable_" + uuid4().hex),
    ):
        impostor = replace(
            provider,
            files=SimpleNamespace(
                inspect_store=lambda **kwargs: simulated_image(clone),
                detach_store=lambda: None,
            ),
        )
        refused(MembershipLost, state.custody.attach, uuid4(), impostor)
    refused(
        MembershipLost,
        state.custody.fence,
        stamp,
        lambda value: FencingProof(value, uuid4()),
    )
    state.ledger.drain(owner)
    state.ledger.retire(owner)
    refused(
        MembershipLost, state.custody.attach, stamp.authority, provider, previous=stamp
    )
    refused(MembershipLost, state.custody.fence, stamp, lambda _: None)
    refused(
        MembershipLost,
        state.custody.fence,
        stamp,
        lambda _: FencingProof(state.holder.stamp, uuid4()),
    )
    state.custody.fence(stamp, lambda value: FencingProof(value, uuid4()))
    fresh = state.custody.attach(stamp.authority, provider, previous=stamp)
    assert fresh.stamp.generation == 2
    fresh.detach()
    marked_inventory(state)


def marked_inventory(state):
    """Metadata-only owner handoff. No Android provider or file is opened."""
    directory = AndroidObject("7", "11", "00000004", token_hex(32))
    database = AndroidObject("7", "12", "80000001", token_hex(32))
    file = AndroidFile(token_hex(32), "writable_" + uuid4().hex, directory, database)
    image = simulated_image(file)

    def provider(current):
        return replace(
            state.holder.provider,
            files=SimpleNamespace(inspect_store=lambda **kwargs: current, detach_store=lambda: None),
        )

    attach = state.custody.attach
    holder = attach(uuid4(), provider(image))
    stamp = holder.stamp
    holder.detach()
    alias = replace(file, store=token_hex(32), resource="writable_" + uuid4().hex)
    refused(MembershipLost, attach, uuid4(), provider(simulated_image(alias)))
    for changed in (
        replace(file, database=replace(database, creationId=token_hex(32))),
        replace(file, directory=replace(directory, creationId=token_hex(32))),
        replace(file, database=replace(database, generation="80000002")),
        WorkingFile(file.store, file.resource, 7, 12, "2025-02-03 04:05:06 +0000"),
    ):
        altered = replace(simulated_image(changed), backup=image.backup)
        refused(MembershipLost, attach, stamp.authority, provider(altered), previous=stamp)
    fresh = attach(stamp.authority, provider(image), previous=stamp)
    assert fresh.stamp.generation == 2
    fresh.detach()


def close(state):
    state.resources.close()
    owner_files.close(state)


def exercise_custody(owners, members):
    caller, first = members[0], members[-1]
    nodes = tuple(dict.fromkeys((caller, first)))
    owners.call(nodes, setup)

    def run(node, action, *args):
        return owners.call((node,), action, *args)[node]

    try:
        authority = uuid4()
        old, saved = run(first, start, authority)
        run(caller, compete)
        run(first, missing_owner)
        for op, trait in (
            (Op.BULK_IMPORT, SessionTrait.TYPED_IMPORT),
            (Op.MIGRATION_APPLY, SessionTrait.REBUILD),
        ):
            run(caller, issue, saved[1][0], old.owner, op, (trait,))
        pending = run(caller, issue, saved[0][0], old.owner)
        run(first, release, saved)
        run(caller, blocked, pending)
        fresh, _ = run(caller, start, authority, old, saved)
        assert fresh.generation == 2 and (fresh.owner != old.owner or len(nodes) == 1)
        run(first, blocked, pending)
        key = run(first, issue, saved[1][0], fresh.owner)
        operation = run(caller, save, key, saved[1])
        run(caller, release, saved)
        run(first, verify_status, saved[1], operation)
        run(first, backup, authority, fresh, saved)
        return dict(owners=nodes, generation=fresh.generation, aliases=len(saved))
    finally:
        owners.call(nodes, close)
