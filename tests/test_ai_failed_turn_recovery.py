"""A terminal failed turn permits a fresh user prompt without losing history."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from schemii.common.admin_config import AiPolicy
from schemii.common.ai.pi import PiError, PiReply
from schemii.common.api.errors import ApiProblem
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.schemii.ai.repository import AiConflictError
from test_ai_app_lifecycle import fixture
from test_schemoo_ai_conversations import setup, send


@pytest.mark.parametrize('claimed',[False,True])
def test_schemii_failed_turn_allows_followup_and_preserves_prior_failure(claimed):
    service, chat, turn, _ = fixture({})
    if claimed:
        service.repository.claim_turn('owner-a',chat.id,turn.id)
    before = service.repository.list_messages('owner-a',chat.id,100)
    service.repository.fail_turn('owner-a',chat.id,turn.id,'provider_failure','Provider request failed')
    assert service.repository.get_chat('owner-a',chat.id).status == 'failed'
    service.status = lambda owner:{'providers':[{'id':chat.provider_id,'available':True,'models':[{'id':chat.model_id,'status':'active'}]}]}
    followup = service.send('owner-a',chat.id,SimpleNamespace(expected_chat_revision=chat.revision,
        expected_design_revision=1,text='Please try a different approach',result_context_operation_id=None))
    new_turn = followup[0] if isinstance(followup,tuple) else followup
    assert new_turn.id != turn.id and new_turn.status == 'queued'
    assert service.repository.get_chat('owner-a',chat.id).status == 'working'
    old = service.repository.get_turn('owner-a',chat.id,turn.id)
    assert old.status == 'failed' and old.error_code == 'provider_failure'
    history = service.repository.list_messages('owner-a',chat.id,100)
    assert history[:-1] == before and history[-1].text == 'Please try a different approach'
    with pytest.raises(AiConflictError):
        service.repository.create_turn('owner-a',chat.id,'Duplicate',None,10,10,100)


def test_schemoo_failed_turn_allows_distinct_followup_and_preserves_history():
    conversations,store,runtime,adapter,chat = setup([PiError('provider_failure'),PiReply('Recovered successfully',())])
    failed = send(conversations,chat,'First question')
    assert failed['status'] == 'failed'
    assert not conversations.active
    recovered = send(conversations,failed,'A different followup')
    assert recovered['status'] == 'idle' and recovered['error'] is None
    assert [message['text'] for message in recovered['messages'] if message['role']=='user'] == ['First question','A different followup']
    assert recovered['messages'][-1]['text'] == 'Recovered successfully'


def test_terminal_read_failure_releases_capacity_and_preserves_saved_reply(monkeypatch):
    failure = MetadataStorageUnavailableError("terminal read")
    policy = AiPolicy(maximum_concurrent_turns=1, maximum_concurrent_turns_per_user=1)
    service, store, _, _, chat = setup([PiReply("Saved reply", ()), PiReply("Next reply", ())], policy=policy)
    turn = service.send("alice", chat["id"], {"text": "First", "expectedRevision": chat["revision"]})
    get = store.get

    def read_while_working(*args):
        value = get(*args)
        if value["status"] == "idle":
            raise failure
        return value

    with monkeypatch.context() as patch, pytest.raises(MetadataStorageUnavailableError) as caught:
        patch.setattr(store, "get", read_while_working)
        service.run("alice", chat["id"], turn["turnId"])
    assert caught.value is failure
    assert not service.active
    saved = service.snapshot("alice", chat["id"])
    assert saved["status"] == "idle" and saved["messages"][-1]["text"] == "Saved reply"
    assert saved["progress"]["state"] == "failed"
    assert all(stage["state"] != "running" for stage in saved["progress"]["stages"])
    assert send(service, saved)["messages"][-1]["text"] == "Next reply"


@pytest.mark.parametrize("also_fail_read", [False, True])
def test_failed_error_write_releases_slot_before_persisted_recovery(monkeypatch, also_fail_read):
    failure = MetadataStorageUnavailableError("terminal write")

    def unavailable(*args):
        if also_fail_read:
            patch.setattr(store, "get", Mock(side_effect=MetadataStorageUnavailableError("secondary read")))
        raise failure

    policy = AiPolicy(maximum_concurrent_turns=1, maximum_concurrent_turns_per_user=1)
    service, store, _, adapter, chat = setup(
        [PiError("provider_failed"), PiReply("Other chat", ()), PiReply("Recovered", ())], policy=policy)
    other = service.create("alice", chat)
    turn = service.send("alice", chat["id"], {"text": "First", "expectedRevision": chat["revision"]})
    with monkeypatch.context() as patch, pytest.raises(MetadataStorageUnavailableError) as caught:
        patch.setattr(store, "update", unavailable)
        service.run("alice", chat["id"], turn["turnId"])
    assert caught.value is failure
    assert not service.active
    interrupted = service.snapshot("alice", chat["id"])
    assert interrupted["status"] == "working"
    assert interrupted["progress"]["state"] == "failed"
    assert send(service, other)["messages"][-1]["text"] == "Other chat"
    with pytest.raises(ApiProblem) as busy:
        send(service, interrupted)
    assert busy.value.code == "ai_chat_busy"

    store.prune(recover=True)
    recovered = service.snapshot("alice", chat["id"])
    assert recovered["status"] == "failed" and recovered["revision"] == turn["revision"] + 1
    assert recovered["messages"] == turn["messages"] and not adapter.executed
    assert send(service, recovered)["messages"][-1]["text"] == "Recovered"


def test_cancelled_turn_cannot_release_or_finish_its_successor():
    def late_reply(*args, **kwargs):
        cancelled = service.cancel("alice", chat["id"])
        service.send("alice", chat["id"], {"text": "New", "expectedRevision": cancelled["revision"]})
        return PiReply("Late", ())

    service, _, _, _, chat = setup([late_reply, PiReply("Current", ())])
    newer = send(service, chat)
    assert newer["status"] == "working"
    assert newer["progress"]["turnId"] == newer["turnId"]
    assert newer["progress"]["state"] == "working" and "Late" not in str(newer)
    service.run("alice", chat["id"], newer["turnId"])
    assert service.snapshot("alice", chat["id"])["messages"][-1]["text"] == "Current"
