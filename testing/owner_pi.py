"""Independent app processes and real metadata, with scripted Pi wire responses."""

from time import time
from types import SimpleNamespace
from uuid import UUID, uuid4

from owner_permits import permits, refused
from schemii.common.admin_config import AiPolicy
from schemii.common.ai.credential_lease import CredentialChanged
from schemii.common.ai.pi import PiError, PiRuntime
from schemii.common.ai.pi_bindings import PiBindings
from schemii.common.ai.pi_pool import RuntimeRef
from schemii.common.ai.prototype import cancel
from schemii.common.ai.turns import Attempt, LANE, TurnOwners
from schemii.common.api.errors import ApiProblem
from schemii.common.metadata.permits import Limits

ACTOR = "owner_fixture"
KEY = "codex-prototype"
PROVIDER = "openai-codex"


class Scripted:
    def __init__(self, refs):
        self.refs = list(refs)
        self.sent = []

    def select(self, *args):
        return self.resolve(self.refs[-1])

    def resolve(self, ref):
        if ref not in self.refs:
            raise ApiProblem(503, "unavailable", "Replaced runtime")
        return Peer(ref, self)


class Peer:
    def __init__(self, runtime, pool):
        self.runtime, self.pool = runtime, pool

    def call(self, path, body=None, **kw):
        body = body or {}
        self.pool.sent.append((self.runtime, path, body.get("id")))
        if path == "/claims":
            self.pool.last_claim = str(uuid4())
            return {"id": self.pool.last_claim}
        if path == "/claims/stop":
            return {"status": "joined"}
        if path == "/models":
            return {"models": [{"id": "fixture", "providerId": PROVIDER}]}
        if path == "/logins":
            return {
                **body,
                "id": body["operationId"],
                "expiresAt": int(time() * 1000) + 60000,
                "status": "pending",
            }
        assert path == "/logins/status"
        return {
            **body,
            "credentialId": KEY,
            "generation": self.pool.generation,
            "expiresAt": int(time() * 1000) + 60000,
            "status": "succeeded",
            "credential": {"type": "oauth", "n": 1},
        }


def prepare(state, refs):
    turns = TurnOwners(AiPolicy(), state.metadata.connection_factory)
    turns.permits = permits(state)
    state.pi = PiBindings(Scripted(refs), turns)


def login(state):
    store = state.metadata.ai_credentials
    generation = store.begin_login(ACTOR, KEY, PROVIDER)["generation"]
    reply = state.pi.call(
        "/logins", dict(owner=ACTOR, credentialId=KEY, generation=generation)
    )
    return reply["id"], generation, state.pi.pool.refs[-1]


def poll(state, issued):
    ticket, generation, ref = issued
    state.pi.pool.generation = generation
    before = len(state.pi.pool.sent)
    refused(
        ApiProblem, state.pi.call, "/logins/status", dict(owner="observer", id=ticket)
    )
    assert len(state.pi.pool.sent) == before
    body = dict(owner=ACTOR, id=ticket)
    reply = state.pi.call("/logins/status", body)
    assert state.pi.pool.sent[-1] == (ref, "/logins/status", ticket)
    assert state.pi.install(ACTOR, ticket, state.metadata.ai_credentials, reply)
    state.pi.call("/logins/cancel", body)
    refused(ApiProblem, state.pi.call, "/logins/status", body)


def expire(state, ticket):
    with state.metadata.connection_factory() as db:
        assert (
            db.execute(
                "UPDATE metadata.pi_calls SET deadline=clock_timestamp() WHERE id=%s",
                (UUID(ticket),),
            ).rowcount
            == 1
        )
    refused(ApiProblem, state.pi.call, "/logins/status", dict(owner=ACTOR, id=ticket))


def add(state, new):
    state.pi.pool.refs.append(new)
    assert state.pi.models(ACTOR) == [{"id": "fixture", "providerId": PROVIDER}]
    assert state.pi.pool.sent[-1][0] == new


def cancel_unavailable(state, issued):
    ticket, generation, ref = issued
    pool = state.pi.pool
    app_state = SimpleNamespace(pi_client=state.pi, services=state)
    request = SimpleNamespace(app=SimpleNamespace(state=app_state))
    actor = SimpleNamespace(user_id=ACTOR)
    body = dict(owner=ACTOR, id=ticket)
    pool.generation = generation
    reply = state.pi.call("/logins/status", body)
    pool.refs.remove(ref)
    assert refused(ApiProblem, cancel, ticket, request, actor).code == "pi_stop_pending"
    pool.refs.append(ref)
    refused(ApiProblem, state.pi.call, "/logins/status", body)
    assert not state.pi.install(ACTOR, ticket, state.metadata.ai_credentials, reply)
    expire(state, ticket)
    for _ in range(3):
        login(state)
    assert refused(ApiProblem, login, state).code == "pi_login_capacity"
    assert pool.sent[-1] == (ref, "/claims/stop", pool.last_claim)
    assert cancel(ticket, request, actor) == {"status": "cancelled"}
    state.pi.reap()


def withdraw_before_send(state):
    key = Attempt("schemii", ACTOR, "test", "withdraw")
    with state.metadata.connection_factory() as db, db.cursor() as cursor:
        state.pi.turns.reserve(cursor, key, PROVIDER)
    store = state.metadata.ai_credentials
    sent = state.pi.pool.sent
    before = len(sent)
    with state.pi.turns.run(key, lambda *_: None):
        error = refused(
            PiError,
            PiRuntime(state.pi, store, None).run,
            ACTOR,
            "withdraw",
            PROVIDER,
            "fixture",
            "system",
            "prompt",
            [],
            is_authorized=lambda: sent[-1][1] != "/claims",
        )
        assert error.code == "permission_changed"
    assert [path for _, path, _ in sent[before:]] == [
        "/models",
        "/claims",
        "/claims/stop",
    ]
    with store.lease(ACTOR, KEY, PROVIDER) as current:
        assert current.credential == {"type": "oauth", "n": 1}


def configure(state):
    state.pi.turns.permits.configure(LANE, Limits(2, 2, 2), expected_revision=0)


def start(state, turn):
    state.key = Attempt("schemii", ACTOR, "test", turn)
    with state.metadata.connection_factory() as db, db.cursor() as cursor:
        state.pi.turns.reserve(cursor, state.key, PROVIDER)
    state.ctx = state.pi.turns.run(state.key, lambda *_: None)
    state.ctx.__enter__()
    state.held = state.metadata.ai_credentials.lease(ACTOR, KEY, PROVIDER).__enter__()
    state.client, state.ticket = state.pi.exchange(
        ACTOR, state.held, "turn", turn=turn, model="fixture"
    )
    return state.client.runtime, str(state.ticket)


def stop(state, turn, ref, ticket):
    pool = state.pi.pool
    before = len(pool.sent)
    assert state.pi.cancel("observer", turn)
    assert len(pool.sent) == before
    assert state.pi.cancel(ACTOR, turn)
    assert pool.sent[-1] == (ref, "/claims/stop", ticket)


def terminal(state):
    refused(
        CredentialChanged,
        state.pi.publish,
        state.client,
        state.ticket,
        state.held,
        dict(
            type="error",
            code="cancelled",
            generation=state.held.generation,
            credential={"type": "oauth", "n": 2},
        ),
    )
    state.held.close()
    state.ctx.__exit__(None, None, None)


def lost_terminal(state):
    state.held.close()
    state.ctx.__exit__(None, None, None)
    stranded = state.pi.turns.permits.stranded(LANE)
    assert [item.operation for item in stranded] == [state.key.id]


def joined_provider(state, ref, ticket):
    state.pi.reap()
    assert (ref, "/claims/stop", ticket) in state.pi.pool.sent
    assert not state.pi.turns.permits.stranded(LANE)
    # Provider closure alone does not establish the result of a token refresh.
    lease = state.metadata.ai_credentials.lease(ACTOR, KEY, PROVIDER)
    refused(CredentialChanged, lease.__enter__)


def refresh(state):
    state.held = state.metadata.ai_credentials.lease(ACTOR, KEY, PROVIDER).__enter__()
    assert state.held.credential["n"] == 2
    state.client, state.ticket = state.pi.exchange(ACTOR, state.held, "refresh")
    return state.client.runtime, str(state.ticket)


def revoke(state, ref, ticket):
    state.metadata.ai_credentials.delete(ACTOR, KEY)
    state.pi.reap()
    assert (ref, "/claims/stop", ticket) in state.pi.pool.sent


def late(state):
    refused(
        CredentialChanged,
        state.pi.publish,
        state.client,
        state.ticket,
        state.held,
        dict(
            type="result",
            generation=state.held.generation,
            credential={"type": "oauth", "n": 3},
        ),
    )
    state.held.close()


def lost(state, ticket, ref):
    before = len(state.pi.pool.sent)
    state.pi.pool.refs.remove(ref)
    state.pi.pool.refs.append(RuntimeRef(ref.route_id, uuid4()))
    refused(ApiProblem, state.pi.call, "/logins/status", dict(owner=ACTOR, id=ticket))
    assert len(state.pi.pool.sent) == before


def exercise_pi(report, stage, owners, members, joined, profile, contract, enroll):
    def call(key, action, *args):
        return owners.call([key], action, *args)[key]

    sender, reader, controller = (members[i % len(members)] for i in range(3))
    with stage("pi-next-runtime"):
        refs = [RuntimeRef(uuid4(), uuid4()) for _ in range(3)]
        owners.call(members, prepare, refs[:2])
        call(sender, configure)
        issued = call(sender, login)
        owners.call(members, add, refs[2])
        call(controller, cancel_unavailable, issued)
        issued = call(sender, login)
        call(reader, poll, issued)
        call(sender, withdraw_before_send)
    with stage("pi-stop"):
        dispatch = call(sender, start, "turn-1")
        call(controller, stop, "turn-1", *dispatch)
        call(sender, terminal)
    with stage("pi-revoke"):
        dispatch = call(sender, refresh)
        call(reader, revoke, *dispatch)
        call(sender, late)
    with stage("pi-lost-terminal"):
        call(reader, poll, call(sender, login))
        dispatch = call(sender, start, "turn-2")
        call(sender, lost_terminal)
        call(controller, joined_provider, *dispatch)
    with stage("pi-replacement"):
        expired = call(sender, login)
        call(controller, expire, expired[0])
        original = call(sender, login)
        peers = owners.lose(sender)
        grown = owners.grow(len(members))
        replacement = next(key for key in grown if key not in peers)
        owners.call([replacement], enroll, contract, joined[sender])
        call(replacement, prepare, refs)
        call(replacement, poll, original)
        ticket, _, ref = call(replacement, login)
        call(replacement, lost, ticket, ref)
        report.update(
            killed=sender,
            survivors=peers,
            pi={"members": len(members), "runtimes": [2, 3], "replay": False},
        )
