"""Deterministic handoffs between assistant turns on one conversation."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import MagicMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.ai.pi import PiReply
from schemii.common.api.errors import install_api_error_handlers
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.repository import PostgresAiRepository
from schemii.schemii.ai.routes import router
from schemii.schemii.ai.service import AiService
from test_assistant_target_operations import database_services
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
            assert service.stream(owner, chat.id) == {
                "turnId": second.id,
                "text": "Replacement",
            }
            service.cancel_turn(owner, chat.id, second.id)
            assert cancelled == [(owner, second.id)]
            assert not service._streams and service._stream_bytes == 0
        finally:
            resume.set()
            finish.set()
        new.result(timeout=3)
    assert repo.get_turn(owner, chat.id, second.id).status == "cancelled"


def test_terminal_snapshot_never_includes_a_successor_prompt(monkeypatch):
    owner, repo, chat, first, service, _ = setup_flow(
        lambda *args, **kwargs: PiReply("Answer", ())
    )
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
        read = pool.submit(
            service.progress, owner, chat.id, 0, chat.revision, False, None, 0
        )
        try:
            assert observed.wait(3)
            second, _ = repo.create_turn(owner, chat.id, "New prompt", None, 4, 2, 100)
        finally:
            resume.set()
        page = read.result(timeout=3)
    assert page.status == "idle" and page.turn_id == first.id
    assert [message.text for message in page.messages] == ["Question", "Answer"]
    latest = service.progress(
        owner, chat.id, page.next_sequence, chat.revision, True, None, 0
    )
    assert latest.status == "working" and latest.turn_id == second.id
    assert latest.messages[-1].text == "New prompt"


def waiting_for_approval(count=1, *, expired=False):
    owner, repo, chat, turn, service, _ = setup_flow(
        Mock(return_value=PiReply("Finished without running the reads.", ())),
        AiCapabilities(raw_sql_read=True, read_approval_required=True),
    )
    services = database_services(owner, designs=service.services.designs)
    service = AiService(repo, service.runtime, services)
    binding = service._action_target(owner, chat, services.workspaces.get(), "data_read", {"sql": "SELECT 1"})
    repo.claim_turn(owner, chat.id, turn.id)
    expires = datetime.now(timezone.utc) + timedelta(days=-1 if expired else 1)
    proposals = [
        repo.create_proposal(
            owner,
            chat.id,
            turn.id,
            "raw_sql_read",
            "data_read",
            "Check stock",
            {"sql": f"SELECT {i}"},
            service._proposal_digest(chat, 1, 0, "raw_sql_read", "data_read", {"sql": f"SELECT {i}"}, binding),
            1,
            0,
            False,
            expires,
            chat.revision,
        )
        for i in range(count)
    ]
    repo.save_continuation(
        owner, chat.id, turn.id, {"pendingProposalIds": [p.id for p in proposals]}
    )
    repo.pause_turn(owner, chat.id, turn.id)
    service.run_turn = Mock(wraps=service.run_turn)
    app = FastAPI()
    app.include_router(router)
    install_api_error_handlers(app)
    app.state.ai_service = service
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=owner, authentication_source="local_prototype"
    )
    return TestClient(app), owner, repo, chat, turn, proposals, service.run_turn


def submit_approval(client, chat, proposals):
    path = f"/ai/chats/{chat.id}"
    items = [
        {
            "expectedChatRevision": chat.revision,
            "expectedProposalRevision": p.revision,
            "proposalDigest": p.digest,
            "confirmed": True,
        }
        for p in proposals
    ]
    if len(items) == 1:
        return client.post(
            f"{path}/proposals/{proposals[0].id}/executions", json=items[0]
        )
    return client.post(
        f"{path}/proposal-batch/executions",
        json={
            "items": [dict(item, proposalId=p.id) for item, p in zip(items, proposals)]
        },
    )


@pytest.mark.parametrize("count", [1, 2], ids=["before-resume", "between-actions"])
def test_approval_remains_in_flight_until_the_request_hands_off(count, monkeypatch):
    client, owner, repo, chat, turn, proposals, runner = waiting_for_approval(count)
    service = client.app.state.ai_service
    path = f"/ai/chats/{chat.id}/activity?view=snapshot"
    finished, release = Event(), Event()
    finish = repo.finish_operation

    def pause_after_commit(*args, **kwargs):
        result = finish(*args, **kwargs)
        finished.set()
        assert release.wait(3)
        return result

    monkeypatch.setattr(
        "schemii.schemii.ai.reads.execute_batch",
        lambda *args, expected, sources: {"results": []},
    )
    monkeypatch.setattr(repo, "finish_operation", pause_after_commit)
    with client, ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(submit_approval, client, chat, proposals)
        try:
            assert finished.wait(3)
            page = client.get(path).json()
            assert page["status"] == "waiting_approval" and page["approvalInFlight"]
            assert [p["status"] for p in page["proposals"]] == ["succeeded"] + [
                "pending"
            ] * (count - 1)
            runner.assert_not_called()
        finally:
            release.set()
        assert request.result(timeout=3).is_success
        end = client.get(path).json()
        assert end["status"] == "idle" and not end.get("approvalInFlight")
        assert len(end["operations"]) == count
        runner.assert_called_once_with(owner, chat.id, turn.id)
        assert not service._approvals


@pytest.mark.parametrize("count", [1, 2], ids=["single", "batch"])
def test_expired_approval_keeps_turn_retryable_without_dispatch_or_execution(count):
    client, owner, repo, chat, turn, proposals, runner = waiting_for_approval(
        count, expired=True
    )
    path = f"/ai/chats/{chat.id}"
    with client:
        result = submit_approval(client, chat, proposals)
        assert result.status_code == 409 and "expired" in result.text
        runner.assert_not_called()
        page = client.get(f"{path}/activity?view=snapshot").json()
        assert not page.get("approvalInFlight")
        assert page["status"] == page["turnStatus"] == "waiting_approval"
        assert [p["status"] for p in page["proposals"]] == ["expired"] * count
        assert [p["revision"] for p in page["proposals"]] == [
            p.revision + 1 for p in proposals
        ]
        assert all(repo.get_proposal(owner, chat.id, p.id) == p for p in proposals)
        assert client.post(f"{path}/continue").json() == {"resumed": True}
        assert client.post(f"{path}/continue").json() == {"resumed": False}
    runner.assert_called_once_with(owner, chat.id, turn.id)
    assert repo.get_turn(owner, chat.id, turn.id).status == "succeeded"
    assert repo.list_operations(owner, chat.id) == []


def test_postgres_snapshot_reads_expiry_without_writing_or_locking_proposals():
    connection = MagicMock()
    connection.__enter__.return_value = connection
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = {
        "status": "waiting_approval",
        "turn_status": "waiting_approval",
        "changed_chat": None,
        "turn_id": "turn_" + "a" * 32,
        "events": [],
        "error_message": None,
    }
    repo = PostgresAiRepository(lambda: connection)
    repo.progress("alice", "chat", 0, 1, True, 100)
    setup, *queries = [call.args[0].strip() for call in cursor.execute.call_args_list]
    assert "REPEATABLE READ" in setup and "READ ONLY" in setup
    assert any("ai_proposals" in query for query in queries)
    assert all(
        query.startswith("SELECT") and "FOR UPDATE" not in query for query in queries
    )


def test_execution_cursor_skips_only_the_same_running_action_and_returns_resumed_receipt():
    client, owner, repo, chat, turn, proposals, runner = waiting_for_approval()
    (proposal,) = proposals
    operation, _, _ = repo.begin_operation(
        owner,
        chat.id,
        proposal.id,
        proposal.revision,
        proposal.digest,
        chat.revision,
        proposal.capability,
        datetime.now(timezone.utc),
    )
    path = f"/ai/chats/{chat.id}/activity?view=snapshot&revision={chat.revision}"
    cursor = f"{path}&executingProposalId={proposal.id}"
    with client:
        assert client.get(path).json()["proposals"][0]["status"] == "executing"
        assert client.post(f"/ai/chats/{chat.id}/continue").json() == {"resumed": False}
        runner.assert_not_called()
        tick = client.get(cursor).json()
        assert tick["status"] == "waiting_approval" and tick["turnId"] == turn.id
        assert tick["approvalInFlight"]
        assert not {"messages", "proposals", "operations", "responses"}.intersection(
            tick
        )
        assert (
            "proposals"
            in client.get(f"{path}&executingProposalId=prop_{'a' * 32}").json()
        )
        repo.finish_operation(owner, chat.id, operation.id, status="succeeded")
        repo.resume_turn(owner, chat.id, turn.id)
        resumed = client.get(cursor).json()
        assert resumed["status"] == "working"
        assert (
            resumed["operations"][0]["status"]
            == resumed["proposals"][0]["status"]
            == "succeeded"
        )


def test_dismissal_at_capacity_keeps_continue_guidance_in_waiting_turn_snapshot():
    client, owner, repo, chat, turn, proposals, runner = waiting_for_approval()
    path = f"/ai/chats/{chat.id}"
    for _ in range(2):
        other = repo.create_chat(
            owner, chat.workspace_id, "Busy", "provider", "model", AiCapabilities()
        )
        active, _ = repo.create_turn(owner, other.id, "Working", None, 4, 2, 100)
    with client:
        assert client.delete(f"{path}/proposals/{proposals[0].id}").status_code == 200
        runner.assert_not_called()
        page = client.get(f"{path}/activity?view=snapshot").json()
        assert page["status"] == page["turnStatus"] == "waiting_approval"
        assert page["approvalInFlight"] is False
        assert page["events"] == client.get(f"{path}/activity").json()["events"]
        (notice,) = page["events"]
        assert notice["payload"]["code"] == "ai_capacity_reached"
        assert notice["payload"]["turnId"] == turn.id
        assert "Use Continue" in notice["payload"]["message"]
        assert (
            client.get(
                f"{path}/activity?view=progress&after={page['nextSequence']}"
            ).json()["events"]
            == []
        )
        assert client.post(f"{path}/continue").status_code == 429
        runner.assert_not_called()
        repo.cancel_turn(owner, other.id, active.id)
        assert client.post(f"{path}/continue").json() == {"resumed": True}
    runner.assert_called_once_with(owner, chat.id, turn.id)
    assert repo.get_turn(owner, chat.id, turn.id).status == "succeeded"
    assert repo.list_operations(owner, chat.id) == []
