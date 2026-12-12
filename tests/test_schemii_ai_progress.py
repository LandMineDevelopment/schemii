"""Deterministic handoffs between assistant turns on one conversation."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

from schemii.common.ai.pi import PiReply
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
