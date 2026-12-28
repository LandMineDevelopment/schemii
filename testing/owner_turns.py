"""One deployment quota, independent issuers and an interrupted approved tool."""

from contextvars import Context
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from owner_permits import permits, refused
from schemii.common.admin_config import AiPolicy
from schemii.common.ai.conversation_store import ConversationStore
from schemii.common.ai.turns import Attempt, LANE
from schemii.common.api.errors import ApiProblem
from schemii.common.errors import MetadataCapacityError
from schemii.common.metadata.membership import MembershipLost
from schemii.common.metadata.permits import Limits, Termination
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.repository import AiConflictError, PostgresAiRepository
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository

ACTOR = "owner_fixture"


def start(state):
    factory = state.metadata.connection_factory
    state.ai = PostgresAiRepository(factory)
    state.ai.turns.permits = permits(state)
    state.chats = {
        p: ConversationStore(factory, AiPolicy(), p, turns=state.ai.turns)
        for p in ("schemoo", "schemer")
    }


def create(state, profile):
    state.ai.turns.permits.configure(LANE, Limits(2, 1, 2), expected_revision=0)
    workspace = PostgresWorkspaceRepository(state.metadata.connection_factory).create(
        ACTOR,
        WorkspaceCreateRecord(
            name="Turn",
            connection_id=profile,
            database="conformance",
            namespace="public",
        ),
        expected_connection_revision=state.connections.get(ACTOR, profile).revision,
    )
    chat = state.ai.create_chat(
        ACTOR,
        workspace.id,
        "Test",
        "fixture",
        "model",
        AiCapabilities(design_changes=True),
    )
    queued, _ = state.ai.create_turn(ACTOR, chat.id, "Read", None, 20)
    assert "admission" not in queued.model_dump()
    return queued.admission


def message(state, product, actor, busy=False):
    store = state.chats[product]
    chat = store.create(
        actor,
        dict(
            id="chat_" + uuid4().hex,
            modelId="fixture",
            providerId="fixture",
            revision=1,
            messages=[],
            activity=[],
            updatedAt=datetime.now(timezone.utc).isoformat(),
            status="idle",
        ),
    )

    def send(value):
        value.update(status="working", turnId="turn_" + uuid4().hex)

    if busy:
        problem = refused(
            ApiProblem, store.update, actor, chat["id"], send, 1, start=True
        )
        assert problem.status_code == 429 and store.get(actor, chat["id"]) == chat
        return
    value = store.update(actor, chat["id"], send, 1, start=True)
    return Attempt.message(product, actor, chat["id"], value["turnId"])


def read(state, key):
    return state.chats[key.product].get(key.actor, key.chat)["status"]


def recover(state):
    assert not state.ai.recover_interrupted()
    for store in state.chats.values():
        store.prune(True)


def pause(state, key):
    repo = state.ai
    with repo.turns.run(key, repo.interrupt):
        assert repo.claim_turn(ACTOR, key.chat, key.turn)
        proposal = repo.create_proposal(
            ACTOR,
            key.chat,
            key.turn,
            "design_changes",
            "design_change",
            "Test",
            {"fixture": True},
            "a" * 64,
            1,
            1,
            False,
            datetime.now(timezone.utc) + timedelta(minutes=1),
        )
        repo.pause_turn(ACTOR, key.chat, key.turn)
    return Attempt("schemii", ACTOR, key.chat, key.turn, proposal.id)


def wrong_owner(state, key):
    def dispatch():
        with state.ai.turns.run(key, state.ai.interrupt):
            raise AssertionError("wrong owner dispatched")

    refused(MembershipLost, dispatch)


def begin(repo, key):
    return repo.begin_operation(
        ACTOR,
        key.chat,
        key.approval,
        1,
        "a" * 64,
        1,
        "design_changes",
        datetime.now(timezone.utc),
        required_actions=(),
    )[0]


def hold(state, key):
    # A synchronous operation is inside the approval scope when its process dies.
    repo = state.ai
    state.running = repo.turns.run(key, repo.interrupt, provider="fixture")
    state.running.__enter__()
    operation = begin(repo, key)
    refused(AiConflictError, begin, repo, key)
    return operation.id


def reconcile(state, key, operation):
    repo = state.ai
    assert repo.get_turn(ACTOR, key.chat, key.turn).status == "waiting_approval"
    assert repo.get_operation(ACTOR, key.chat, operation).status == "uncertain"
    assert repo.get_proposal(ACTOR, key.chat, key.approval).status == "failed"
    ledger = repo.turns.permits
    stranded = ledger.stranded(LANE)
    assert len(stranded) == 1 and stranded[0].operation == key.id
    # The controller reaped this exact PID, no provider was ever started.
    assert ledger.reconcile(stranded[0], lambda t: Termination(t, "terminated"))
    with repo.turns.run(
        Attempt("schemii", ACTOR, key.chat, key.turn, key.approval),
        repo.interrupt,
        provider="fixture",
    ):
        refused(AiConflictError, begin, repo, key)
    resumed = repo.resume_turn(ACTOR, key.chat, key.turn)
    assert resumed and resumed.admission.id != key.id
    with repo.turns.run(resumed.admission, repo.interrupt):
        assert repo.claim_turn(ACTOR, key.chat, key.turn)
        repo.finish_turn(ACTOR, key.chat, key.turn, "Inspect first")
    assert repo.get_operation(ACTOR, key.chat, operation).status == "uncertain"


def finish(state, key):
    store = state.chats[key.product]
    assert read(state, key) == "working"
    with store.turns.run(key, store.interrupt):
        assert store.check_turn(key.actor, key.chat, key.turn)
        store.update(key.actor, key.chat, lambda value: value.update(status="idle"))
    assert read(state, key) == "idle"


def checkout_failure(state):
    store = state.chats["schemer"]
    turns = store.turns

    def unavailable():
        raise MetadataCapacityError("checkout unavailable")

    def dispatch():
        with turns.run(key, store.interrupt):
            raise AssertionError("undispatched turn reached provider")

    key = message(state, store.product, "checkout")
    factory = turns.factory
    try:
        turns.factory = unavailable
        refused(MetadataCapacityError, dispatch)
    finally:
        turns.factory = factory
    assert read(state, key) == "failed"

    # A duplicate invocation must never retire the current dispatch.
    key = message(state, store.product, "checkout")
    control = turns.permits.control

    def join():
        with turns.run(key, store.interrupt):
            Context().run(refused, MembershipLost, dispatch)
            turns.verify(key)
            turns.permits.control = unavailable

    try:
        refused(MetadataCapacityError, join)
    finally:
        turns.permits.control = control
    assert read(state, key) == "working"
    store.prune()
    assert read(state, key) == "failed"
    finish(state, message(state, store.product, "checkout"))


def exercise_turns(report, stage, owners, members, joined, profile, contract, enroll):
    def call(who, action, *args):
        return owners.call([who], action, *args)[who]

    first, second, third = (members[i % len(members)] for i in range(3))
    with stage("turn-admission"):
        owners.call(members, start)
        key = call(first, create, profile)
        call(first, checkout_failure)
        if first != second:
            call(second, wrong_owner, key)
        call(second, message, "schemoo", ACTOR, True)
        held = call(third, message, "schemer", "second_actor")
        call(second, message, "schemoo", "third_actor", True)
        call(third, recover)
        pending = call(first, pause, key)
        call(second, recover)
        # Join the unrelated document before potentially killing its owner.
        call(third, finish, held)
    with stage("turn-approval"):
        operation = call(second, hold, pending)
        if second != third:
            call(third, recover)
        peers = owners.lose(second)
        report.update(killed=second, survivors=peers)
        workers = owners.grow(len(members))
        replacement = next(k for k in workers if k not in peers)
        call(replacement, enroll, contract, joined[second])
        call(replacement, start)
    with stage("turn-recovery"):
        call(replacement, recover)
        call(replacement, reconcile, pending, operation)
        report["turns"] = {
            "owners": len(members),
            "no_replay": True,
            "approval": "uncertain",
        }
