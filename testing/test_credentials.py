"""Offline public Pi exchanges. All envelopes contain local fixture markers."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from unittest import TestCase

from schemii.common.ai.credential_lease import CredentialChanged
from schemii.common.ai.credential_store import MemoryAiCredentialStore
from schemii.common.ai.instance_provider_store import MemoryInstanceAiProviderStore
from schemii.common.ai.pi import PiError, PiRuntime
from schemii.common.ai.prototype import PiClient

CODEX = "openai-codex"
KEY = "codex-prototype"
ORIGINAL = {"type": "oauth", "version": 1}
ROTATED = {"type": "oauth", "version": 2}


class LocalPi(PiClient):
    def __init__(self, exchange):
        super().__init__("https://fixture.invalid", "synthetic")
        self.exchange = exchange
        self.on_models = None

    def call(self, path, body=None):
        if path == "/models":
            if self.on_models:
                self.on_models()
            return {"models": [{"providerId": CODEX, "id": "fixture"}]}
        if path == "/models/refresh":
            return self.exchange(body)
        assert path == "/turns/cancel"

    def stream(self, request, timeout):
        result = self.exchange(json.loads(request.data))
        return BytesIO(json.dumps(result).encode() + b"\n")


class CredentialExchanges(TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.personal = MemoryAiCredentialStore(clock=lambda: self.now)
        self.shared = MemoryInstanceAiProviderStore()
        self.connect()
        for actor in ("a", "b"):
            self.shared.upsert_grant(
                actor, "schemii", provider_id=CODEX, model_id="fixture"
            )

    def connect(self):
        generation = self.personal.begin_login("a", KEY, CODEX)["generation"]
        assert self.personal.install("a", KEY, CODEX, ORIGINAL, generation)
        with self.personal.lease("a", KEY, CODEX) as lease:
            lease.share(self.shared)

    def runtime(self, exchange):
        client = LocalPi(exchange)
        return PiRuntime(
            client,
            self.personal,
            None,
            opener=client.stream,
            instance_store=self.shared,
        )

    def ask(self, runtime, actor="a", shared=True):
        return runtime.run(
            actor,
            "test",
            "instance-codex" if shared else CODEX,
            "fixture",
            "system",
            "prompt",
            [],
            zen_scope=lambda: ("schemii", None, None),
        )

    def test_shared_overlap_and_cancelled_terminal(self):
        def respond(body):
            other = self.runtime(
                lambda _: self.fail("occupied credential dispatched twice")
            )
            for call in (lambda: self.ask(other, "b"), other.test_instance_codex):
                with self.assertRaises(PiError) as rejected:
                    call()
                self.assertEqual(rejected.exception.code, "busy")
            with self.personal.lease("a", KEY, CODEX) as independent:
                self.assertEqual(independent.credential, ORIGINAL)
            return dict(
                type="error",
                code="cancelled",
                generation=body["generation"],
                credential=ROTATED,
            )

        with self.assertRaises(PiError) as cancelled:
            self.ask(self.runtime(respond))
        self.assertEqual(cancelled.exception.code, "cancelled")
        with self.shared.lease(CODEX) as current:
            self.assertEqual(current.credential, ROTATED)
        self.assertFalse(current.credential)

    def test_revocation_while_discovering(self):
        def revoked(body):
            if body["owner"] == "a":
                self.personal.delete("a", KEY)
            else:
                self.shared.clear_credential(CODEX)
            return dict(
                type="result",
                models=[],
                generation=body["generation"],
                credential=ROTATED,
            )

        runtime = self.runtime(revoked)
        result = runtime.status("a", refresh=True)
        self.assertTrue(result["healthy"])
        self.assertFalse(
            next(p for p in result["providers"] if p["id"] == CODEX)["authenticated"]
        )
        with self.assertRaises(PiError) as revoked:
            runtime.test_instance_codex()
        self.assertEqual(revoked.exception.code, "credentials_changed")
        self.assertFalse(self.personal.list("a"))
        self.assertFalse(self.shared.status(CODEX)["connected"])

    def test_overlap_preserves_only_a_confirmed_credential(self):
        def busy(body):
            return dict(
                type="error", code="busy", generation=body["generation"],
                credential=dict(body["credential"]),
            )

        runtime = self.runtime(busy)
        for request in (runtime.test_instance_codex, lambda: self.ask(runtime)):
            with self.assertRaises(PiError) as rejected:
                request()
            self.assertEqual(rejected.exception.code, "busy")
            with self.shared.lease(CODEX) as lease:
                self.assertEqual(lease.credential, ORIGINAL)
        with self.assertRaises(PiError):
            self.ask(self.runtime(lambda _: dict(type="error", code="busy")))
        self.assertFalse(self.shared.status(CODEX)["connected"])

    def test_revocation_during_supported_inventory(self):
        runtime = self.runtime(
            lambda body: dict(
                type="result",
                models=[],
                generation=body["generation"],
                credential=ROTATED,
            )
        )

        runtime.client.on_models = lambda: self.shared.clear_credential(CODEX)
        with self.assertRaises(PiError) as revoked:
            runtime.test_instance_codex()
        self.assertEqual(revoked.exception.code, "credentials_changed")
        self.assertIsNone(runtime.instance_codex_catalog()["catalogCheckedAt"])

    def test_lost_publication_and_inactivity(self):
        def interrupted(body):
            raise TimeoutError()

        with self.assertRaises(PiError):
            self.ask(self.runtime(interrupted), shared=False)
        self.assertFalse(self.personal.list("a"))
        with self.assertRaises(CredentialChanged), self.personal.lease("a", KEY, CODEX):
            self.fail("Unconfirmed rotation was reused")
        self.connect()
        with self.personal.lease("a", KEY, CODEX) as held:
            held.dispatch()
            self.now += timedelta(days=31)
            self.assertEqual(self.personal.expire_inactive(), 1)
            with self.assertRaises(CredentialChanged):
                held.publish(dict(generation=held.generation, credential=ROTATED))

    def test_immutable_key_never_rotates(self):
        self.shared.set_key("synthetic")
        with (
            self.shared.lease("opencode") as first,
            self.shared.lease("opencode") as second,
        ):
            first.dispatch()
            second.dispatch()
            first.publish(
                dict(generation=first.generation, credential=first.credential)
            )
            with self.assertRaises(CredentialChanged):
                second.publish(dict(generation=second.generation, credential=ROTATED))
        with self.shared.lease("opencode") as same:
            self.assertEqual(same.credential["key"], "synthetic")
            self.shared.clear_key()
            with self.assertRaises(CredentialChanged):
                same.check()

    def test_renew_and_reject_late_dispatch(self):
        with self.personal.lease("a", KEY, CODEX) as old:
            self.now += timedelta(seconds=20)
            old.check()
            self.now += timedelta(seconds=17)
            old.check()
            self.now += timedelta(seconds=31)
            with self.personal.lease("a", KEY, CODEX) as live:
                self.assertEqual(old.generation, live.generation)
                self.assertNotEqual(old.attempt, live.attempt)
                with self.assertRaises(CredentialChanged):
                    old.dispatch()
                old.close()
                live.dispatch()
                live.publish(dict(generation=live.generation, credential=ROTATED))
