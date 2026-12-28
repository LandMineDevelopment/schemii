"""Private fleet admission with deterministic DNS and no running services."""

import asyncio
import json
import os
import socket
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, Request

from schemii.common.api.errors import ApiProblem
from schemii.common.api.routes import router
from schemii.common.metadata.membership import MemberRef, MembershipLost
from schemii.fleet_ingress import Discovery, IngressDirectory, serve


class RehearsalTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.ref = MemberRef(uuid4(), 9, uuid4(), uuid4())
        self.alias = f"schemii-route-{self.ref.route_id.hex}."
        self.records = {
            self.alias: ["172.21.1.20"],
            socket.gethostname(): ["172.21.1.20", "172.22.1.20"],
            "schemii-ingress.": ["172.21.1.2", "172.21.1.5", "172.21.4.31"],
        }

    def addresses(self, name, *_):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, 0))
            for ip in self.records[name]
        ]

    async def test_health_and_peer_authority_track_current_aliases(self):
        app = FastAPI()
        app.include_router(router)
        db = SimpleNamespace(execute=lambda *_: None, cursor=lambda: nullcontext(db))
        member = SimpleNamespace(
            ref=self.ref,
            identity=SimpleNamespace(roles=("api",)),
            accepting=True,
            live=True,
            membership=SimpleNamespace(connections=lambda: nullcontext(db)),
            guard=lambda *_args, **_kwargs: None,
        )
        sources = SimpleNamespace(
            directory=None,
            backends=SimpleNamespace(for_locality=lambda _locality: ()),
            permits=SimpleNamespace(owner=member, ref=self.ref, role="api"),
        )
        app.state.auth = SimpleNamespace(
            enabled=True, store=SimpleNamespace(factory=None)
        )
        app.state.accepting = True
        app.state.services = SimpleNamespace(
            connections=sources,
            metadata=SimpleNamespace(
                storage="postgres",
                durable=True,
                serving=member,
                check_readiness=lambda: None,
            ),
        )

        async def probe():
            messages = []

            async def send(message):
                messages.append(message)

            await app(
                dict(
                    type="http",
                    path="/api/v1/readiness",
                    method="GET",
                    query_string=b"",
                    headers=[],
                ),
                None,
                send,
            )
            return messages[0]["status"], json.loads(messages[1]["body"]).get("reason")

        self.assertEqual(await probe(), (200, None))
        with (
            patch.dict(os.environ, {"SCHEMII_PRIVATE_REHEARSAL": "1"}),
            patch("socket.getaddrinfo", self.addresses),
        ):
            with self.assertRaises(RuntimeError):
                async with serve(app, member, discovery=None, concurrency=1):
                    self.fail("node-local authentication admitted")
            app.state.auth.store.factory = member.membership.connections
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(RuntimeError):
                    async with serve(app, member, discovery=None, concurrency=1):
                        self.fail("implicit private defaults admitted")
                owner = f"shard-{self.ref.route_id.hex}.cluster.test"
                dns = Discovery(owner=owner, ingress="edge.cluster.test")
                self.records[owner + "."] = self.records[self.alias]
                self.records["edge.cluster.test."] = ["10.1.2.3"]
                async with serve(app, member, discovery=dns, concurrency=1) as operator:
                    self.assertEqual(await probe(), (200, None))
                    self.assertEqual(
                        await operator.addresses(), frozenset(["10.1.2.3"])
                    )
                    self.records["edge.cluster.test."] = []
                    self.assertEqual(await probe(), (503, "ingress_unavailable"))
            async with serve(app, member, discovery=None, concurrency=1) as ingress:
                self.assertIs(sources.directory, ingress.handoffs.directory)
                self.assertEqual(await probe(), (200, None))

                def peer(ip):
                    return Request(dict(type="http", client=(ip, 5555)))

                for ip in self.records["schemii-ingress."]:
                    await ingress.verify_peer(peer(ip))
                self.records["schemii-ingress."] = ["172.21.4.42"]
                with self.assertRaises(ApiProblem):
                    await ingress.verify_peer(peer("172.21.1.2"))
                await ingress.verify_peer(peer("172.21.4.42"))
                healthy = self.records.copy()
                for name, addresses in (
                    (self.alias, []),
                    (self.alias, ["172.21.1.20", "172.21.4.41"]),
                    (self.alias, ["172.21.4.41"]),
                    ("schemii-ingress.", []),
                    ("schemii-ingress.", ["172.21.1.20"]),
                    ("schemii-ingress.", ["172.21.4.42", "127.0.0.1"]),
                ):
                    self.records = {**healthy, name: addresses}
                    self.assertEqual(await probe(), (503, "ingress_unavailable"))
                    with self.assertRaises(MembershipLost):
                        await ingress.verify_peer(peer("172.21.4.42"))
                self.records = healthy
                self.assertEqual(await probe(), (200, None))
        self.assertIsNone(sources.directory)
        self.assertIsNone(app.state.owner_ingress)
        with self.assertRaises(MembershipLost):
            await ingress.addresses()

    async def test_disconnected_caller_does_not_cancel_or_duplicate_dns(self):
        started, release = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()
        calls = []

        def delayed(name, *args):
            if name == self.alias:
                calls.append(name)
                loop.call_soon_threadsafe(started.set)
                self.assertTrue(release.wait(2))
            return self.addresses(name, *args)

        resolver = IngressDirectory(
            Discovery(owner=self.alias[:-1], ingress="schemii-ingress")
        )
        with patch("socket.getaddrinfo", delayed):
            try:
                caller = asyncio.create_task(resolver())
                await asyncio.wait_for(started.wait(), 1)
                caller.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await caller
                other = asyncio.create_task(resolver())
                await asyncio.sleep(0)
                release.set()
                self.assertEqual(
                    await other, frozenset(self.records["schemii-ingress."])
                )
                self.assertEqual(calls, [self.alias])
            finally:
                release.set()
                await resolver.close()
