"""Single-server admission shares one budget even without metadata."""

from contextvars import Context
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import TestCase

from schemii.common.admin_config import AiPolicy
from schemii.common.ai.conversation_store import ConversationStore
from schemii.common.ai.conversations import Conversations
from schemii.common.errors import MetadataCapacityError
from schemii.schemii.ai.turns import TurnStream
from schemii.common.ai.turns import Attempt, current_attempt
from schemii.common.api.errors import ApiProblem
from schemii.common.metadata.membership import MembershipLost
from schemii.schemii.ai.service import AiService
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.repository import InMemoryAiRepository


class AssistantTurns(TestCase):
    def test_handoff(self):
        policy = AiPolicy(
            maximum_concurrent_turns=1, maximum_concurrent_turns_per_user=1
        )
        repo = InMemoryAiRepository(policy)
        chat = repo.create_chat(
            "owner", "ws_" + "a" * 32, "Chat", "fixture", "model", AiCapabilities()
        )
        queued, _ = repo.create_turn("owner", chat.id, "Read", None, 20)
        key = queued.admission
        self.assertNotIn("admission", queued.model_dump())
        model = ConversationStore(None, policy, "schemoo", turns=repo.turns)
        model.create(
            "owner",
            dict(
                id="other",
                providerId="fixture",
                revision=1,
                modelId="fixture",
                messages=[],
                activity=[],
                updatedAt=datetime.now(timezone.utc).isoformat(),
                status="idle",
            ),
        )

        def send():
            model.update(
                "owner",
                "other",
                lambda v: v.update(status="working", turnId="turn_" + "b" * 32),
                1,
                start=True,
            )

        with repo.turns.run(key, repo.interrupt):
            self.assertTrue(repo.claim_turn(key.actor, key.chat, key.turn))
            tool = Attempt("schemii", key.actor, key.chat, key.turn, "proposal")
            with repo.turns.run(tool, repo.interrupt, provider="fixture"):
                self.assertEqual(current_attempt.get(), key)
                with self.assertRaises(ApiProblem) as busy:
                    Context().run(send)
                self.assertEqual(busy.exception.status_code, 429)
            repo.pause_turn(key.actor, key.chat, key.turn)
        send()
        message = Attempt.message("schemoo", "owner", "other", "turn_" + "b" * 32)
        with model.turns.run(message, model.interrupt):
            Context().run(
                model.update, "owner", "other", lambda v: v.update(status="idle")
            )
            self.assertFalse(model.check_turn("owner", "other", message.turn))
            with self.assertRaises(ApiProblem):
                model.update("owner", "other", lambda v: v.update(status="working"))
        resumed = repo.resume_turn(key.actor, key.chat, key.turn)
        self.assertNotEqual(resumed.admission, key)
        with self.assertRaises(MembershipLost), repo.turns.run(key, repo.interrupt):
            self.fail("An earlier callback claimed the resumed turn")
        with repo.turns.run(resumed.admission, repo.interrupt):
            self.assertTrue(repo.claim_turn(key.actor, key.chat, key.turn))
            repo.finish_turn(key.actor, key.chat, key.turn, "Done")

    def test_only_confirmed_answers_are_visible(self):
        policy = AiPolicy()
        repo = InMemoryAiRepository(policy)
        ai = AiService(
            repo,
            None,
            SimpleNamespace(admin_config=SimpleNamespace(ai=policy)),
            connection_access=SimpleNamespace(),
        )
        chat = repo.create_chat(
            "owner", "ws_" + "a" * 32, "Chat", "fixture", "model", AiCapabilities()
        )
        for success in (False, True):
            turn, _ = repo.create_turn("owner", chat.id, "Read", None, 20)
            with repo.turns.run(turn.admission, repo.interrupt):
                self.assertTrue(repo.claim_turn("owner", chat.id, turn.id))
                ai._store_transient_response("owner", chat.id, turn.id, "Answer")
                self.assertEqual(ai.transient_responses("owner", chat.id), [])
                if success:
                    repo.finish_turn("owner", chat.id, turn.id, "Temporary")
                else:
                    repo.fail_turn(
                        "owner", chat.id, turn.id, "interrupted", "Interrupted"
                    )
            visible = ai.transient_responses("owner", chat.id)
            self.assertEqual(
                [item.turn_id for item in visible], [turn.id] if success else []
            )

    def test_checkout_failure_releases_only_its_local_callback(self):
        policy = AiPolicy()
        services = SimpleNamespace(admin_config=SimpleNamespace(ai=policy))
        repo = InMemoryAiRepository(policy)
        ai = AiService(repo, None, services, connection_access=SimpleNamespace())
        model = Conversations(
            ConversationStore(None, policy, "schemoo", turns=repo.turns),
            None,
            services,
            None,
        )
        owner, chat, turn = "owner", "chat", "turn_" + "b" * 32
        admission = Attempt("schemii", owner, chat, turn)
        ai._streams[owner, chat, turn] = TurnStream(turn, 1, admission)
        model.active[owner, chat] = {"turnId": turn}

        def unavailable():
            raise MetadataCapacityError("no metadata connections")

        repo.turns.factory = unavailable
        for key, run, slots in (
            (admission, lambda: ai.run_turn(owner, chat, admission), ai._streams),
            (
                Attempt.message("schemoo", owner, chat, turn),
                lambda: model.run(owner, chat, turn),
                model.active,
            ),
        ):
            with repo.turns.callback(key), self.assertRaises(MembershipLost):
                run()
            self.assertTrue(slots)
            with self.assertRaises(MetadataCapacityError):
                run()
            self.assertFalse(slots)

    def test_resume_overlaps_previous_cleanup(self):
        policy = AiPolicy(maximum_concurrent_turns_per_user=2)
        repo = InMemoryAiRepository(policy)
        ai = AiService(
            repo,
            None,
            SimpleNamespace(admin_config=SimpleNamespace(ai=policy)),
            connection_access=SimpleNamespace(),
        )
        chat = repo.create_chat(
            "owner", "ws_" + "a" * 32, "Chat", "fixture", "model", AiCapabilities(design_changes=True)
        )
        turn, _ = repo.create_turn("owner", chat.id, "Read", None, 20)
        identity = "owner", chat.id, turn.id
        old = TurnStream(
            turn.id, 1, turn.admission, data=bytearray(b"old"), truncated=True
        )
        ai._streams[identity] = old
        ai._stream_bytes = len(old.data)
        with repo.turns.run(turn.admission, repo.interrupt):
            repo.claim_turn(*identity)
            repo.create_proposal(
                *identity,
                "design_changes",
                "design_change",
                "Test",
                {"fixture": True},
                "a" * 64,
                1,
                1,
                False,
                datetime(2099, 1, 1, tzinfo=timezone.utc),
            )
            repo.save_continuation(*identity, {"pendingProposalIds": []})
            self.assertTrue(repo.register_turn_runtime(*identity, chat.revision))
            self.assertEqual(ai.stream("owner", chat.id)["text"], "old")
            ai._pause_turn(*identity)
            self.assertNotIn(identity, ai._streams)
            resumed = Context().run(ai.ready_continuation, "owner", chat.id)
            self.assertFalse(ai._stream_active(turn.admission))
            self.assertEqual(ai.stream("owner", chat.id), {})
            self.assertFalse(old.data)
            self.assertEqual(ai._stream_bytes, 0)
        with repo.turns.run(resumed.admission, repo.interrupt):
            self.assertTrue(repo.claim_turn(*identity))
            repo.finish_turn(*identity, "Fresh")
