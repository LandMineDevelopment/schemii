"""One deployment quota, independent issuers and an interrupted approved tool."""

from contextvars import Context
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from owner_permits import permits, provision, refused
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
        "openai",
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


def pause(state, key, profile):
    repo = state.ai
    with repo.turns.run(key, repo.interrupt):
        assert repo.claim_turn(ACTOR, key.chat, key.turn)
        review = dict(reviewId=str(uuid4()), workspaceId="sw_" + uuid4().hex,
                      revision=1, digest="b" * 64)
        repo.save_continuation(
            ACTOR, key.chat, key.turn,
            {"workingSource": {"connectionId": profile, "review": review}},
        )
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
    state.ledger.renew(state.member)
    state.running = repo.turns.run(key, repo.interrupt, provider="openai")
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
        provider="openai",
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


def actor(state):
    from schemii.common.auth.store import AuthStore

    with AuthStore(state.metadata.connection_factory).transaction(write=True) as tx:
        tx["users"][ACTOR] = dict(
            id=ACTOR,
            username=ACTOR,
            display_name=ACTOR,
            disabled=False,
            is_admin=False,
            password_hash="unused",
        )


def allow(state, ai, reviewed=False):
    with state.file_auth.store.transaction(write=True) as tx:
        role = tx["roles"]["file_admin"]
        for grant in role["connections"]:
            grant.update(allow_ai=ai, allow_ai_write=reviewed)
        if reviewed:
            # The ordinary catalog lookup prefers the row editor. Only the
            # second role authorizes the complete reviewed attachment.
            for grant in role["connections"]:
                grant.update(allow_row_updates=False)
            tx["roles"]["editor"] = dict(
                role, id="editor", name="Row editor",
                connections=[dict(g, allow_row_updates=True, allow_ai_write=False,
                                  allow_schema_apply=False, allow_schema_changes=False)
                             for g in role["connections"]],
            )


def attachment(state, chat, profile, key=None, alias=None, reviewed=False, history=None):
    from functools import partial
    from schemii.common.ai.targets import assistant_session
    from schemii.common.ai.placement import require_source
    from schemii.common.connections.directory import Directory
    from schemii.common.connections.handoff import Handoffs, Intent
    from schemii.common.metadata.routing import ReservationConflict
    from schemii.product_placement import resolve
    from schemii.schemii.ai.working import select, WorkingSource

    state.ledger.renew(state.member)
    lane = state.receiver if key else state.caller
    sources = lane.connections
    sources.directory = Directory(lane.routes, sources)
    api = Handoffs(sources.directory, partial(resolve, sources))
    session = state.file_session

    def authorized(cursor, operation, *, locked):
        return api.place(cursor, ACTOR, operation, locked=locked, session=session)

    if key is None:
        purpose = (
            "assistant.schemii.review" if reviewed else "assistant.schemii.messages"
        )
        intent = Intent("assistant.schemii." + history, chat) if history else Intent(purpose, chat, profile)
        op = api.issue(ACTOR, session, intent)
        handoff = lane.routes.reserve(op, authorized)
        return handoff, lane.routes.resolve(handoff, authorized)
    if alias is None:
        refused(PermissionError, lane.routes.consume, key, authorized)
        return
    dispatch = lane.routes.consume(key, authorized)
    chosen = api.receive(session, dispatch)
    refused(ReservationConflict, api.receive, session, dispatch)
    token = assistant_session.set(session)
    try:
        with api.deliver(chosen, dispatch):
            target = state.ai.get_chat(ACTOR, chat)

            def read(identifier):
                bound = select(
                    sources.for_product("schemii"),
                    ACTOR,
                    target,
                    WorkingSource(connection_id=identifier),
                )
                require_source(
                    sources, ACTOR, "schemii", chat, [bound], revision=target.revision
                )

                return bound

            binding = read(profile)
            if history:
                from types import SimpleNamespace
                from schemii.schemii.ai.working import CATALOG, propose

                assert chosen.path == f"/api/v1/schemii/ai/chats/{chat}/{history}"
                assert chosen.method == "GET" and chosen.plan.role_id == "file_admin"
                service = SimpleNamespace(connection_access=sources.for_product("schemii"))
                propose(service, ACTOR, target, WorkingSource(connection_id=profile), binding, CATALOG, {})
            elif reviewed:
                preview(sources.for_product("schemii"), profile, session, binding)
            assert refused(ApiProblem, read, alias).code == "ai_source_changed"
    finally:
        assistant_session.reset(token)


def preview(access, profile, session, binding):
    from schemii.common.ai.reviews import inspect_file
    from schemii.common.backends import TargetOperation as Op
    from schemii.common.backends.design import DefinitionEdit
    from schemii.schemii.migrations.working_service import AssistantApproval

    def authorized(operation):
        return access.use_operation(
            ACTOR,
            profile,
            operation,
            also=AssistantApproval.operations,
            expected=binding,
            write_session=session,
        )

    # Only the design editor gets native schema evidence. The assistant
    # compares its readable fingerprint, then rehearses the verified design.
    with authorized(Op.INSPECT_CATALOG) as target, target.adapter.session("main") as db:
        dialect = target.adapter.dialect
        schema = db.inspect_catalog()
        edit = DefinitionEdit(
            kind="table",
            name="parts",
            sql="CREATE TABLE parts(id INTEGER PRIMARY KEY, title TEXT NOT NULL, memo TEXT)",
        )
        design = dialect.edit_design(dialect.import_design(schema).document, (edit,))
    _, readable = inspect_file(access, binding, also=AssistantApproval.operations)
    assert schema.fingerprint == readable.schema.fingerprint
    with (
        authorized(Op.MIGRATION_REVIEW) as target,
        target.adapter.session("main") as db,
    ):
        plan = db.plan_rebuild(design, source_fingerprint=schema.fingerprint)
        assert plan.table == "parts" and plan.rows == 2


def unavailable_history(state, chat):
    from schemii.common.connections.handoff import Intent
    from schemii.product_placement import resolve

    with state.metadata.connection_factory() as db, db.cursor() as cursor:
        def select(actor, verb):
            return resolve(state.caller.connections, cursor, actor, state.file_session,
                           Intent("assistant.schemii." + verb, chat))

        # Use a missing attachment, then a provider that cannot accept one.
        cursor.execute(
            """UPDATE schemii.ai_turn_continuations s
               SET state=jsonb_set(s.state,'{workingSource,connectionId}',to_jsonb(%s::text))
               FROM schemii.ai_turns t WHERE t.id=s.turn_id AND t.chat_id=%s""",
            ("work_" + uuid4().hex, chat),
        )
        assert cursor.rowcount == 1
        assert select(ACTOR, "activity") is None
        refused(PermissionError, select, ACTOR, "continue")
        db.rollback()
        cursor.execute("UPDATE schemii.ai_chats SET provider_id='opencode' WHERE id=%s", (chat,))
        assert select(ACTOR, "proposals") is None
        refused(PermissionError, select, ACTOR, "continue")
        refused(PermissionError, select, "other", "activity")
        db.rollback()


def exercise_attachment(owners, call, caller, remote, key, stage):
    import owner_custody
    import owner_files

    nodes = tuple(dict.fromkeys((caller, remote)))
    call(caller, actor)
    call(caller, provision)
    owners.call(nodes, owner_custody.setup)
    call(remote, owner_files.publish)
    stamp, saved = call(remote, owner_custody.start, uuid4())
    profile, alias = (entry[0] for entry in saved)
    chat = key.chat
    pending = call(caller, pause, key, profile)
    call(remote, allow, True)
    old, destination = call(caller, attachment, chat, profile)
    assert destination == stamp.owner
    call(remote, allow, False)
    call(remote, allow, True)
    call(remote, attachment, chat, profile, old)
    new, destination = call(caller, attachment, chat, profile)
    assert destination == stamp.owner
    call(remote, attachment, chat, profile, new, alias)
    with stage("routed-rebuild"):
        call(remote, allow, True, True)
        routed, destination = call(caller, attachment, chat, profile, None, None, True)
        assert destination == stamp.owner
        call(remote, attachment, chat, profile, routed, alias, True)
    with stage("pending-history"):
        for history in ("activity", "proposals"):
            route, destination = call(caller, attachment, chat, profile, None, None, True, history)
            assert destination == stamp.owner
            call(remote, attachment, chat, profile, route, alias, True, history)
        call(caller, unavailable_history, chat)
        call(remote, detach)
    # Failed processes are reaped by Owners. A second send to a dead worker
    # would replace its original redacted failure with a broken pipe.
    owners.call(nodes, owner_custody.close)
    return pending


def detach(state):
    state.holder.detach()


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
        # Join the unrelated document before potentially killing its owner.
        call(third, finish, held)
    with stage("turn-source"):
        pending = exercise_attachment(owners, call, first, third, key, stage)
        call(second, recover)
        report["turn_source"] = {"caller": first, "owner": third, "stale_denied": True}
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
