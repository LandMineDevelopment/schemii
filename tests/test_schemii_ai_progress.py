"""Deterministic handoffs between assistant turns on one conversation."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.ai.pi import PiReply
from schemii.common.api.errors import install_api_error_handlers
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.routes import router
from test_pi_chat_flow import setup_flow


def test_cancelled_startup_cannot_replace_the_new_turn_or_lose_its_stop(monkeypatch):
    starting, resume = Event(), Event()
    streaming, finish = Event(), Event()

    def run(*args, on_text, **kwargs):
        on_text("Replacement")
        streaming.set()
        assert finish.wait(3)
        return PiReply("Late", ())

    owner, repo, chat, first, service, cancelled = setup_flow(run)
    available = service._require_available_model

    def before_registration(*args):
        available(*args)
        if not starting.is_set():
            starting.set()
            assert resume.wait(3)

    monkeypatch.setattr(service, "_require_available_model", before_registration)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(service.run_turn, owner, chat.id, first.id)
        try:
            assert starting.wait(3)
            service.cancel_turn(owner, chat.id, first.id)
            second, _ = repo.create_turn(owner, chat.id, "Again", None, 4, 2, 100)
            new = pool.submit(service.run_turn, owner, chat.id, second.id)
            assert streaming.wait(3)
            resume.set()
            old.result(timeout=3)
            assert repo.external_session_id(owner, chat.id) == second.id
            assert service.stream(owner, chat.id) == {"turnId": second.id, "text": "Replacement"}
            service.cancel_turn(owner, chat.id, second.id)
            assert cancelled == [(owner, second.id)]
            assert not service._streams and service._stream_bytes == 0
        finally:
            resume.set()
            finish.set()
        new.result(timeout=3)
    assert repo.get_turn(owner, chat.id, second.id).status == "cancelled"


def test_terminal_snapshot_never_includes_a_successor_prompt(monkeypatch):
    owner, repo, chat, first, service, _ = setup_flow(lambda *args, **kwargs: PiReply("Answer", ()))
    service.run_turn(owner, chat.id, first.id)
    observed, resume = Event(), Event()
    progress = repo.progress

    def pause_after_observation(*args):
        page = progress(*args)
        observed.set()
        assert resume.wait(3)
        return page

    monkeypatch.setattr(repo, "progress", pause_after_observation)
    with ThreadPoolExecutor(max_workers=1) as pool:
        read = pool.submit(service.progress, owner, chat.id, 0, chat.revision, False, None, 0)
        try:
            assert observed.wait(3)
            second, _ = repo.create_turn(owner, chat.id, "New prompt", None, 4, 2, 100)
        finally:
            resume.set()
        page = read.result(timeout=3)
    assert page.status == "idle" and page.turn_id == first.id
    assert [message.text for message in page.messages] == ["Question", "Answer"]
    latest = service.progress(owner, chat.id, page.next_sequence, chat.revision, True, None, 0)
    assert latest.status == "working" and latest.turn_id == second.id
    assert latest.messages[-1].text == "New prompt"


def waiting_for_approval(count=1, *, expired=False):
    owner, repo, chat, turn, service, _ = setup_flow(
        Mock(return_value=PiReply("Finished without running the reads.", ())),
        AiCapabilities(raw_sql_read=True, read_approval_required=True),
    )
    repo.claim_turn(owner, chat.id, turn.id)
    expires = datetime.now(timezone.utc) + timedelta(days=-1 if expired else 1)
    proposals = [
        repo.create_proposal(owner, chat.id, turn.id, "raw_sql_read", "data_read",
                             "Check stock", {"sql": f"SELECT {i}"}, str(i) * 64,
                             1, 0, False, expires, chat.revision)
        for i in range(count)
    ]
    repo.save_continuation(owner, chat.id, turn.id, {"pendingProposalIds": [p.id for p in proposals]})
    repo.pause_turn(owner, chat.id, turn.id)
    service.run_turn = Mock(wraps=service.run_turn)
    app = FastAPI()
    app.include_router(router)
    install_api_error_handlers(app)
    app.state.ai_service = service
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=owner, authentication_source="local_prototype")
    return TestClient(app), owner, repo, chat, turn, proposals, service.run_turn


@pytest.mark.parametrize("count", [1, 2], ids=["single", "batch"])
def test_expired_approval_keeps_turn_retryable_without_dispatch_or_execution(count):
    client, owner, repo, chat, turn, proposals, runner = waiting_for_approval(count, expired=True)
    path = f"/ai/chats/{chat.id}"
    items = [{"expectedChatRevision": chat.revision, "expectedProposalRevision": p.revision,
              "proposalDigest": p.digest, "confirmed": True} for p in proposals]
    with client:
        if count == 1:
            result = client.post(f"{path}/proposals/{proposals[0].id}/executions", json=items[0])
        else:
            result = client.post(f"{path}/proposal-batch/executions", json={
                "items": [dict(item, proposalId=p.id) for item, p in zip(items, proposals)]})
        assert result.status_code == 409 and "expired" in result.text
        runner.assert_not_called()
        page = client.get(f"{path}/activity?view=snapshot").json()
        assert page["status"] == page["turnStatus"] == "waiting_approval"
        assert [p["status"] for p in page["proposals"]] == ["expired"] * count
        assert client.post(f"{path}/continue").json() == {"resumed": True}
        assert client.post(f"{path}/continue").json() == {"resumed": False}
    runner.assert_called_once_with(owner, chat.id, turn.id)
    assert repo.get_turn(owner, chat.id, turn.id).status == "succeeded"
    assert repo.list_operations(owner, chat.id) == []


def test_dismissal_at_capacity_keeps_continue_guidance_in_waiting_turn_snapshot():
    client, owner, repo, chat, turn, proposals, runner = waiting_for_approval()
    path = f"/ai/chats/{chat.id}"
    for _ in range(2):
        other = repo.create_chat(owner, chat.workspace_id, "Busy", "provider", "model", AiCapabilities())
        active, _ = repo.create_turn(owner, other.id, "Working", None, 4, 2, 100)
    with client:
        assert client.delete(f"{path}/proposals/{proposals[0].id}").status_code == 200
        runner.assert_not_called()
        page = client.get(f"{path}/activity?view=snapshot").json()
        assert page["status"] == page["turnStatus"] == "waiting_approval"
        assert page["events"] == client.get(f"{path}/activity").json()["events"]
        notice, = page["events"]
        assert notice["payload"]["code"] == "ai_capacity_reached"
        assert notice["payload"]["turnId"] == turn.id
        assert "Use Continue" in notice["payload"]["message"]
        assert client.get(f"{path}/activity?view=progress&after={page['nextSequence']}").json()["events"] == []
        assert client.post(f"{path}/continue").status_code == 429
        runner.assert_not_called()
        repo.cancel_turn(owner, other.id, active.id)
        assert client.post(f"{path}/continue").json() == {"resumed": True}
    runner.assert_called_once_with(owner, chat.id, turn.id)
    assert repo.get_turn(owner, chat.id, turn.id).status == "succeeded"
    assert repo.list_operations(owner, chat.id) == []
