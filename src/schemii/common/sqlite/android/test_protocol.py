"""Paired APK bootstrap vectors, request binding, lifetime and refusal checks."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from .frames import ProtocolError, decode_frame
from .protocol import Bootstrap, ExpiredReply, Transcript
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
        assert not isinstance(request, bytes)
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
        inbound = self.owner.request(decode_frame(request))
        assert not isinstance(inbound, bytes)
        reply = self.owner.answer(inbound, result=BOOT.hello())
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

    def test_crossed_cancellation_never_interrupts_a_sibling(self):
        self.acquire()
        other = "d" * 64
        for handle in (READ, other):
            self.done(self.send("OPEN_READ", OPEN, LEASE), dict(handle=handle))
        first = self.send("CALL", QUERY, READ)
        sibling = self.send("CALL", QUERY, other)
        stop = self.client.issue("CANCEL", {"seq": first.seq}, 3000, handle=READ)
        result = dict(columns=["?"], rows=[QUERY["parameters"]], truncated=False)
        answer = self.owner.answer(first, result=result)
        stale = self.owner.request(decode_frame(stop))
        assert isinstance(stale, bytes)
        self.assertEqual(decode_frame(stale)["error"], "STALE")
        self.assertEqual(self.client.reply(decode_frame(answer)), first)
        self.assertEqual(self.client.reply(decode_frame(stale)).op, "CANCEL")
        self.assertEqual(self.owner.pending, {sibling.seq: sibling})
        self.done(sibling, result)
        self.assertEqual(self.client.phase, "serving")

    def test_active_cancel_with_wrong_handle_still_retires_channel(self):
        self.acquire()
        self.done(self.send("OPEN_READ", OPEN, LEASE), dict(handle=READ))
        first = self.send("CALL", QUERY, READ)
        stop = self.client.issue("CANCEL", {"seq": first.seq}, 3000, handle=READ)
        with self.assertRaises(ProtocolError):
            self.owner.request(dict(decode_frame(stop), handle=LEASE))
        self.assertEqual(self.owner.phase, "closed")

    def test_expired_arrival_returns_timeout_before_dispatch(self):
        self.acquire()
        frame = self.client.issue(
            "OPEN_READ", OPEN, 1100, handle=LEASE, authorize=lambda _: PERMIT
        )
        self.now = 1100
        response = self.owner.request(decode_frame(frame))
        assert isinstance(response, bytes)
        self.assertEqual(decode_frame(response)["error"], "TIMEOUT")
        with self.assertRaises(TimeoutError):
            self.client.reply(decode_frame(response))
        self.assertEqual(self.owner.handles, self.client.handles)
        self.done(self.send("DRAIN", {}, LEASE), {})
        self.done(self.send("RELEASE", {}, LEASE), {})

    def test_late_open_reply_only_retains_handle_for_cleanup(self):
        self.acquire()
        opening = self.send("OPEN_READ", OPEN, LEASE, deadline=1100)
        answer = self.owner.answer(opening, result=dict(handle=READ))
        self.now = 1100
        with self.assertRaises(ExpiredReply) as expired:
            self.client.reply(decode_frame(answer))
        self.assertEqual(expired.exception.retired_handle, READ)
        with self.assertRaises(ProtocolError):
            self.send("CALL", QUERY, READ)
        self.done(self.send("CLOSE", {}, READ), {})
        self.assertEqual(self.owner.handles, self.client.handles)

    def test_owner_times_out_only_the_expired_work(self):
        self.acquire()
        other = "d" * 64
        for handle in (READ, other):
            self.done(self.send("OPEN_READ", OPEN, LEASE), dict(handle=handle))
        first = self.send("CALL", QUERY, READ, deadline=1100)
        second = self.send("CALL", QUERY, other)
        self.now = 1100
        result = dict(columns=["?"], rows=[QUERY["parameters"]], truncated=False)
        expired = decode_frame(self.owner.answer(first, result=result))
        self.assertEqual(expired["error"], "TIMEOUT")
        self.assertIsNone(expired["result"])
        with self.assertRaises(TimeoutError):
            self.client.reply(expired)
        self.done(self.send("CLOSE", {}, READ), {})
        self.done(second, result)
        self.done(self.send("CLOSE", {}, other), {})
        self.done(self.send("DRAIN", {}, LEASE), {})
        self.done(self.send("RELEASE", {}, LEASE), {})

    def test_expired_write_never_reports_rollback_or_success(self):
        self.acquire(["MUTATE"])
        args = dict(
            resource=OPEN["resource"],
            evidence=PIN,
            kind="migration_apply",
            review=dict(digest=PIN, confirmed=True),
            operationId="0" * 12 + "40008000" + "1" * 12,
        )
        mutation = self.send("MUTATE", args, LEASE, deadline=1100)
        self.now = 1100
        expired = decode_frame(self.owner.answer(mutation, error="TIMEOUT"))
        self.assertEqual(expired["error"], "UNCERTAIN")
        with self.assertRaises(ExpiredReply) as result:
            self.client.reply(expired)
        self.assertEqual(result.exception.outcome, "UNCERTAIN")
        self.assertFalse(self.owner.pending or self.client.pending)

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
        with self.assertRaises(TimeoutError):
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
