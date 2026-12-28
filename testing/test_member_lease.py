"""The asynchronous owner must fail closed even with a blocked metadata driver."""

import asyncio
from dataclasses import replace
from threading import Event
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import Mock, patch
from uuid import uuid4

from schemii.common.metadata import member_lease
from schemii.common.metadata.membership import (
    ClusterContract,
    MemberIdentity,
    MemberRef,
    Membership,
    MembershipLost,
)
from schemii.upgrades import Change, UpgradeHold


class LeaseTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.identity = MemberIdentity(uuid4(), uuid4(), ("api",))
        self.ref = MemberRef(uuid4(), 1, self.identity.route_id, uuid4())
        self.ledger = Mock(spec=Membership)
        self.ledger.join.return_value = self.ref
        self.lease = member_lease.MemberLease(self.ledger, self.identity)

    def test_reversal_keeps_build_and_deployment(self):
        current = ClusterContract(uuid4(), 4, 1, "a" * 64, "policy", "key")
        change = Change(
            uuid4(), "cluster", "single", current, replace(current, epoch=5)
        )
        for invalid in (
            dict(deployment_id=uuid4()),
            dict(epoch=4),
            dict(epoch=6),
            dict(protocol=2),
            dict(schema_digest="b" * 64),
            dict(policy_version="next"),
            dict(key_version="old"),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(UpgradeHold):
                replace(change, after=replace(change.after, **invalid))

    def test_upgrade_requires_deployable_versions(self):
        current = ClusterContract(uuid4(), 4, 1, "a" * 64, "policy", "key")
        for field in ("policy_version", "key_version"):
            target = replace(current, epoch=5, **{field: "a" * 128})
            change = Change(uuid4(), "cluster", "cluster", current, target)
            for value in ("", "a" * 129, "two words"):
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaises(UpgradeHold),
                ):
                    replace(change, after=replace(target, **{field: value}))

    async def test_observes_operator_drain_before_confirmation(self):
        loop = asyncio.get_running_loop()
        drained = asyncio.Event()
        events = []
        self.ledger.renew.return_value = "draining"

        def confirm(ref):
            events.append(("confirmed", ref))
            loop.call_soon_threadsafe(drained.set)

        self.ledger.acknowledge_drain.side_effect = confirm
        with patch.object(member_lease, "uniform", return_value=0.001):
            async with self.lease.admit() as owner:
                owner.on_withdraw = lambda: events.append(
                    ("withdrawn", owner.accepting)
                )
                await owner.activate()
                await asyncio.wait_for(drained.wait(), 1)
                self.assertTrue(owner.live)
                with self.assertRaises(MembershipLost):
                    owner.guard(None)
                owner.guard(None, existing=True)
        self.assertEqual(events, [("withdrawn", False), ("confirmed", self.ref)])
        self.ledger.retire.assert_called_once_with(self.ref)

    async def test_drain_retains_only_existing_controls(self):
        async with self.lease.admit() as owner:
            self.assertFalse(owner.accepting)
            await owner.activate()
            self.assertTrue(owner.accepting)
            await owner.drain()
            self.assertTrue(owner.live)
            with self.assertRaises(MembershipLost):
                owner.guard(None)
            owner.guard(None, existing=True)
        self.ledger.retire.assert_called_once_with(self.ref)
        self.assertFalse(owner.live)
        with self.assertRaises(MembershipLost):
            async with owner.admit():
                self.fail("reused a retired incarnation")

    async def test_close_withdraws_before_retirement(self):
        async with self.lease.admit() as owner:
            await owner.activate()
            self.ledger.drain.side_effect = lambda ref: self.assertFalse(
                owner.accepting
            )
        self.ledger.drain.assert_called_once_with(self.ref)
        self.ledger.retire.assert_called_once_with(self.ref)

    async def test_stalled_heartbeat_withdraws_before_late_ack(self):
        started, release = Event(), Event()

        def blocked(_ref):
            started.set()
            release.wait(3)

        self.ledger.renew.side_effect = blocked

        async def run():
            async with self.lease.admit() as owner:
                await owner.activate()
                await asyncio.Future()

        with patch.object(member_lease, "LEASE_SECONDS", 0.3):
            worker = asyncio.create_task(run())
            try:
                await asyncio.wait_for(self.lease.lost.wait(), 2)
                self.assertTrue(started.is_set())
                self.assertFalse(self.lease.accepting)
                with self.assertRaises(MembershipLost):
                    self.lease.guard(None, existing=True)
            finally:
                release.set()
                with self.assertRaises(MembershipLost):
                    await worker
        self.assertFalse(self.lease.live)
        self.ledger.retire.assert_not_called()


if __name__ == "__main__":
    main()
