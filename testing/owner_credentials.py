"""Disposable PostgreSQL metadata across independent app processes."""

from copy import copy

from owner_permits import refused
from schemii.common.ai.credential_lease import CredentialBusy, CredentialChanged

OWNER = "owner_fixture"
KEY = "codex-prototype"
PROVIDER = "openai-codex"


def connect(state):
    personal = state.metadata.ai_credentials
    version = personal.begin_login(OWNER, KEY, PROVIDER)["generation"]
    assert personal.install(
        OWNER, KEY, PROVIDER, {"type": "oauth", "index": 1}, version
    )
    with personal.lease(OWNER, KEY, PROVIDER) as held:
        assert held.share(state.metadata.ai_instance_providers)["connected"]


def hold(state):
    candidate = state.metadata.ai_instance_providers.lease(PROVIDER)
    try:
        state.current = candidate.__enter__()
    except CredentialBusy:
        return False
    assert candidate.credential["index"] == 1
    return True


def expire(state):
    with state.metadata.connection_factory() as db:
        assert (
            db.execute(
                """UPDATE metadata.ai_instance_provider_credentials
                      SET refresh_until = clock_timestamp() - interval '1 second'
                      WHERE provider_id = %s AND refresh_attempt IS NOT NULL""",
                (PROVIDER,),
            ).rowcount
            == 1
        )


def late(state):
    refused(CredentialChanged, state.current.dispatch)
    state.current.close()


def cancelled(state):
    state.current.dispatch()
    state.late_result = copy(state.current)
    state.current.publish(
        dict(
            type="error",
            code="cancelled",
            generation=state.current.generation,
            credential={"type": "oauth", "index": 2},
        )
    )
    state.current.close()


def late_publish(state):
    refused(
        CredentialChanged,
        state.late_result.publish,
        dict(
            generation=state.late_result.generation,
            credential={"type": "oauth", "index": 3},
        ),
    )
    state.late_result.close()


def verify_and_start(state):
    state.current = state.metadata.ai_instance_providers.lease(PROVIDER).__enter__()
    assert state.current.credential["index"] == 2
    state.current.dispatch()


def check_lost(state):
    shared = state.metadata.ai_instance_providers
    assert not shared.status(PROVIDER)["connected"]
    refused(CredentialChanged, shared.lease(PROVIDER).__enter__)
    connect(state)


def personal(state):
    with state.metadata.ai_credentials.lease(OWNER, KEY, PROVIDER) as use:
        assert use.credential["index"] == 1


def dispatch(state):
    state.current.dispatch()


def revoked(state):
    state.metadata.ai_instance_providers.clear_credential(PROVIDER)


def reject_revoked(state):
    refused(
        CredentialChanged,
        state.current.publish,
        dict(
            generation=state.current.generation,
            credential={"type": "oauth", "index": 3},
        ),
    )
    state.current.close()


def exercise_credentials(
    report, stage, owners, members, joined, profile, contract, enroll
):
    def call(member, action):
        return owners.call([member], action)[member]

    with stage("credential-contention"):
        call(members[0], connect)
        (winner,) = [
            key for key, success in owners.call(members, hold).items() if success
        ]
        other = next((key for key in members if key != winner), winner)
        call(other, personal)
        call(other, expire)
        if other == winner:
            call(winner, late)
        assert call(other, hold)
        if other != winner:
            call(winner, late)
        call(other, cancelled)
    with stage("credential-recovery"):
        call(winner, verify_and_start)
        call(other, late_publish)
        peers = owners.lose(winner)
        grown = owners.grow(len(members))
        replacement = next(key for key in grown if key not in peers)
        owners.call([replacement], enroll, contract, joined[winner])
        call(replacement, expire)
        call(replacement, check_lost)
    with stage("credential-revoked"):
        assert call(replacement, hold)
        call(replacement, dispatch)
        call(peers[0] if peers else replacement, revoked)
        call(replacement, reject_revoked)
        report.update(
            killed=winner,
            survivors=peers,
            credentials={
                "exclusive": True,
                "cancelled_rotation": True,
                "lost_fenced": True,
                "revoked": True,
            },
        )
