"""Paired APK bootstrap vectors, request binding, lifetime and refusal checks."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from .frames import ProtocolError, decode_frame
from .protocol import Bootstrap, Transcript
from .version import CONTRACT


BOOT = Bootstrap(*[str(i) * 64 for i in range(1, 6)])
STORE = "6" * 64
PIN = "7" * 64
LEASE = "8" * 64
READ = "9" * 64
PERMIT = "a" * 64
OPEN = dict(resource="writable_" + "b" * 32, evidence="c" * 64, purpose="query")
QUERY = dict(
    method="query", sql="SELECT ?", parameters=[["integer", "9007199254740993"]]
)


class WireTests(TestCase):
    def setUp(self):
        self.now = 1000
        self.client = Transcript(BOOT, owner=False, clock=lambda: self.now)
        self.owner = Transcript(BOOT, owner=True, clock=lambda: self.now)
        self.issued = []

    def send(self, op, args, handle=None, deadline=3000):
        def issue(binding):
            self.issued.append(binding)
            return PERMIT

        frame = self.client.issue(op, args, deadline, handle=handle, authorize=issue)
        request = self.owner.request(decode_frame(frame))
        if request.permit:
            self.assertEqual(request.permit, PERMIT)
            self.assertEqual(request.binding(), self.issued[-1])
        return request

    def done(self, request, result=None, error=None):
        frame = self.owner.answer(request, result=result, error=error)
        self.assertEqual(self.client.reply(decode_frame(frame)), request)
        return frame

    def acquire(self, capabilities=None):
        self.done(self.send("HELLO", BOOT.hello()), BOOT.hello())
        args = dict(store=STORE, pin=PIN)
        self.done(
            self.send("ACQUIRE", args),
            dict(
                **args,
                handle=LEASE,
                backup=None,
                operations=capabilities or ["OPEN_READ", "CALL", "NEXT"],
            ),
        )

    def test_contract_matches_paired_build_and_phone_vectors(self):
        path = Path(__file__).parent
        files = ["fields.py", "frames.py", "operations.py", "protocol.py"]
        hashes = {
            file: sha256((path / file).read_bytes()).hexdigest() for file in files
        }
        payload = json.dumps(hashes, separators=(",", ":"), sort_keys=True)
        self.assertEqual(sha256(payload.encode()).hexdigest(), CONTRACT)
        vectors = json.loads(
            (path.parents[4] / "testing/android-hello.json").read_text()
        )
        self.assertEqual(vectors["contract"], CONTRACT)
        request = self.client.issue("HELLO", BOOT.hello(), 3000)
        self.assertEqual(request.hex(), vectors["requestHex"])
        reply = self.owner.answer(
            self.owner.request(decode_frame(request)), result=BOOT.hello()
        )
        self.assertEqual(reply.hex(), vectors["replyHex"])
        self.client.reply(decode_frame(reply))
        self.assertEqual(self.client.phase, "ready")

    def test_bootstrap_mismatch_and_pre_hello_refused(self):
        valid = decode_frame(self.client.issue("HELLO", BOOT.hello(), 3000))
        variations: list[dict] = [
            dict(v=True),
            dict(v=2),
            dict(op="PING", args={}),
            dict(extra=1),
            dict(seq=0),
            dict(seq=True),
            dict(seq=2**53),
            dict(epoch=STORE),
            dict(permit=PERMIT),
            dict(handle=LEASE),
            dict(deadlineMs=1000),
            *[dict(args={**valid["args"], key: PIN}) for key in valid["args"]],
        ]
        for changed in variations:
            owner = Transcript(BOOT, owner=True, clock=lambda: self.now)
            with self.subTest(key=list(changed)), self.assertRaises(ProtocolError):
                owner.request({**valid, **changed})
            self.assertEqual(owner.phase, "closed")
        with self.assertRaises(ProtocolError):
            replace(BOOT, owner_nonce=BOOT.client_nonce)

    def test_one_active_request_per_handle_control_and_replay(self):
        self.acquire()
        self.done(self.send("OPEN_READ", OPEN, LEASE), dict(handle=READ))
        other = "d" * 64
        self.done(self.send("OPEN_READ", OPEN, LEASE), dict(handle=other))
        first = self.send("CALL", QUERY, READ)
        self.assertEqual(
            first.binding().input_digest,
            sha256(
                b'{"method":"query","parameters":[["integer","9007199254740993"]],"sql":"SELECT ?"}'
            ).hexdigest(),
        )
        first.args["parameters"].clear()
        self.assertEqual(first.args, QUERY)
        with self.assertRaises(ProtocolError):
            self.send("CALL", QUERY, READ)
        with self.assertRaises(ProtocolError):
            self.send("CANCEL", {"seq": first.seq}, other)
        second = self.send("CALL", QUERY, other)
        self.done(self.send("CANCEL", {"seq": first.seq}, READ), {})
        self.done(
            second, dict(columns=["?"], rows=[QUERY["parameters"]], truncated=False)
        )
        replay = self.done(first, error="CANCELLED")
        with self.assertRaises(ProtocolError):
            self.client.reply(decode_frame(replay))
        self.assertFalse(self.client.handles)

    def test_request_replay_and_opaque_errors(self):
        self.acquire()
        message = decode_frame(self.client.issue("PING", {}, 3000))
        self.owner.request(message)
        with self.assertRaises(ProtocolError):
            self.owner.request(message)
        self.assertEqual(self.owner.phase, "closed")
        with self.assertRaises(ProtocolError):
            self.client.reply(
                dict(
                    v=1,
                    epoch=BOOT.epoch,
                    seq=message["seq"],
                    status="error",
                    result=None,
                    error="/private/path",
                )
            )

    def test_unavailable_capability_and_no_read_upgrade(self):
        self.acquire(["OPEN_READ"])
        self.done(self.send("OPEN_READ", OPEN, LEASE), dict(handle=READ))
        for op, args, handle in [
            ("CALL", QUERY, READ),
            ("PLAN", {}, READ),
            ("MUTATE", {}, READ),
            ("OPEN_RW", {}, LEASE),
            ("COMMIT", {}, LEASE),
            ("CLOSE", {}, LEASE),
        ]:
            with self.subTest(op=op), self.assertRaises(ProtocolError):
                self.send(op, args, handle)
        self.assertEqual(len(self.issued), 1)

    def test_expiry_and_restricted_purpose_survive_other_traffic(self):
        self.acquire()
        self.done(self.send("OPEN_READ", OPEN, LEASE), dict(handle=READ))
        with self.assertRaises(ProtocolError):
            self.send("CALL", dict(method="catalog"), READ)
        with self.assertRaises(ProtocolError):
            self.send("CALL", QUERY, READ, deadline=3001)
        request = self.send("CALL", QUERY, READ)
        self.now = 2999
        self.done(self.send("PING", {}, deadline=4500), {})
        self.now = 3000
        with self.assertRaises(TimeoutError):
            self.owner.check(request)
        with self.assertRaises(ProtocolError):
            self.client.reply(
                dict(
                    v=1,
                    epoch=BOOT.epoch,
                    seq=request.seq,
                    status="ok",
                    result=dict(columns=["?"], rows=[], truncated=False),
                    error=None,
                )
            )

    def test_only_peer_traffic_counts_and_rebind_cannot_use_old_handles(self):
        self.acquire()
        self.now += 5000
        self.client.issue("PING", {}, 20000)
        self.now += 10000
        with self.assertRaises(ProtocolError):
            self.client.check()
        rebound = Transcript(replace(BOOT, epoch=PIN), owner=True, clock=lambda: 1100)
        with self.assertRaises(ProtocolError):
            rebound.request(
                dict(
                    v=1,
                    epoch=BOOT.epoch,
                    seq=1,
                    op="HELLO",
                    deadlineMs=3000,
                    permit=None,
                    handle=None,
                    args=BOOT.hello(),
                )
            )

    def test_missing_permit_and_lost_ack_never_reuse_sequence(self):
        self.acquire()

        def lost(binding):
            self.assertEqual(binding.seq, 3)
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.client.issue("OPEN_READ", OPEN, 3000, handle=LEASE, authorize=lost)
        self.assertFalse(self.client.pending)
        frame = self.client.issue(
            "OPEN_READ", OPEN, 3000, handle=LEASE, authorize=lambda _: PERMIT
        )
        message = decode_frame(frame)
        self.assertEqual(message["seq"], 4)
        with self.assertRaises(ProtocolError):
            self.owner.request(dict(message, permit=None))

    def test_pending_data_must_finish_before_close_or_drain_ack(self):
        self.acquire()
        self.done(self.send("OPEN_READ", OPEN, LEASE), dict(handle=READ))
        self.send("CALL", QUERY, READ)
        with self.assertRaises(ProtocolError):
            self.send("CLOSE", {}, READ)
        drain = self.send("DRAIN", {}, LEASE)
        with self.assertRaises(ProtocolError):
            self.owner.answer(drain, result={})
        self.assertEqual(self.owner.phase, "closed")

    def test_drain_before_release_and_close_twice(self):
        self.acquire()
        self.done(self.send("OPEN_READ", OPEN, LEASE), dict(handle=READ))
        drain = self.send("DRAIN", {}, LEASE)
        with self.assertRaises(ProtocolError):
            self.send("OPEN_READ", OPEN, LEASE)
        self.done(drain, {})
        with self.assertRaises(ProtocolError):
            self.send("RELEASE", {}, LEASE)
        for _ in range(2):
            self.done(self.send("CLOSE", {}, READ), {})
        self.done(self.send("RELEASE", {}, LEASE), {})
        self.assertEqual(self.owner.phase, "closed")
        self.assertEqual(self.client.phase, "closed")
        self.assertFalse(self.owner.handles)

    def test_default_denies_uninstalled_domain_codecs(self):
        self.done(self.send("HELLO", BOOT.hello()), BOOT.hello())
        with self.assertRaises(ProtocolError):
            self.send("VALIDATE_DESIGN", {"dialectVersion": 1, "design": {}})
        self.assertFalse(self.issued)

    def test_metadata_registration_does_not_claim_storage(self):
        from schemii.common.admin_config import AdminConfig
        from .. import provider

        with (
            patch.dict(
                "os.environ", {"SCHEMII_SQLITE_WRITABLE_ROOT": "/untrusted"}, clear=True
            ),
            patch.object(
                provider.WorkingFiles, "__init__", side_effect=AssertionError
            ) as files,
        ):
            records = provider.register(AdminConfig(), serving=False)
            files.assert_not_called()
            self.assertEqual(len(records), 2)
            self.assertTrue(
                all(
                    r.backend == "sqlite"
                    and r.profile_version == 1
                    and r.open is None
                    and r.files is None
                    for r in records
                )
            )
