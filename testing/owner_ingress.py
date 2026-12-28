"""ASGI handoff on the --owners deployment. The fleet rehearsal covers nginx."""

import asyncio
import json
from dataclasses import replace
from hashlib import sha256
from secrets import token_hex
from uuid import uuid4

import anyio
from fastapi import FastAPI
from owner_grants import ACTOR
from owner_permits import FixtureOwner
from starlette.responses import Response

from schemii.common.api.middleware import install_api_middleware
from schemii.common.api.owner_ingress import Ingress
from schemii.common.auth.service import COOKIE, AuthService
from schemii.common.auth.store import authoring_query
from schemii.common.metadata.permits import Ticket
from schemii.common.metadata.routing import Routes, Selection


def exercise_ingress(state, profile):
    auth = AuthService(
        state.metadata.connection_factory, enabled=True, setup_token=token_hex()
    )
    token = token_hex()
    with state.metadata.connection_factory() as db:
        db.execute(
            """INSERT INTO metadata.auth_sessions VALUES
               (%s,%s,extract(epoch FROM clock_timestamp())+120)""",
            (sha256(token.encode()).hexdigest(), ACTOR),
        )
    try:
        asyncio.run(check(state, auth, token, profile))
    finally:
        auth.logout(token)


async def check(state, auth, token, profile):
    operation, generation = uuid4(), uuid4()
    peer = "192.0.2.18"
    private = "/_schemii/resolve"
    root = "/api/v1/common/operations/"
    reserve = root + operation.hex + "/reserve"
    invoked, reads = [], []
    app = FastAPI()
    app.state.auth = auth
    install_api_middleware(app, import_maps=())

    def place(cursor, actor, op, *, locked, session):
        assert actor == ACTOR and op == operation
        if locked:
            grant = auth.lock_authoring_grant(cursor, actor, profile, "schemii")
        else:
            cursor.execute(*authoring_query(actor, "schemii", connection_id=profile))
            grant = cursor.fetchone()
        assert grant
        return Selection(
            actor, Ticket(state.member, op, generation), 1, grant["grant_revision"], 1
        )

    async def dispatch(request, decision):
        assert decision.operation == operation
        assert decision.selection.actor == ACTOR
        invoked.append(operation)
        assert await request.body() == b"payload"
        return Response(status_code=204)

    @app.get("/status")
    async def status():
        return Response(status_code=204)

    async def send(
        path,
        action,
        expected,
        *,
        host=peer,
        origin="https://localhost",
        duplicate=False,
    ):
        headers = dict(host="localhost", cookie=f"{COOKIE}={token}", origin=origin)
        if action:
            headers["x-schemii-hop"] = action
        if action == "resolve":
            headers["x-schemii-reservation"] = key
        raw = [(k.encode(), v.encode()) for k, v in headers.items()]
        if duplicate:
            raw.append((b"x-schemii-hop", b"dispatch"))
        messages = []

        async def receive():
            assert not reads
            reads.append(path)
            return {"type": "http.request", "body": b"payload"}

        async def collect(message):
            messages.append(message)

        await app(
            dict(
                type="http",
                scheme="https",
                method="POST" if action else "GET",
                path=path,
                query_string=b"",
                headers=raw,
                client=(host, 443),
            ),
            receive,
            collect,
        )
        assert messages[0]["status"] == expected
        return messages

    await send(reserve, "reserve", 404)
    alternate = "192.0.2.19"

    def endpoint(member):
        return Ingress(
            frozenset({peer, alternate}),
            Routes(state.ledger, FixtureOwner(state, member)),
            place,
            dispatch,
            concurrency=1,
        )

    app.state.owner_ingress = endpoint(state.member)
    await send("/status", "", 204)
    await send(reserve, "reserve", 403, origin="https://other.invalid")
    messages = await send(reserve, "reserve", 201)
    key = json.loads(messages[1]["body"])["reservation"]
    path = root + key + "/dispatch"
    await send(private, "resolve", 403, host="192.0.2.99")
    # Simulate a saturated ordinary thread lane during resolution.
    workers = anyio.to_thread.current_default_thread_limiter()
    previous = workers.total_tokens
    try:
        workers.total_tokens = 1
        async with workers:
            messages = await asyncio.wait_for(
                send(private, "resolve", 204, host=alternate), 2
            )
    finally:
        workers.total_tokens = previous
    assert (
        dict(messages[0]["headers"])[b"x-schemii-owner"]
        == state.member.route_id.hex.encode()
    )
    await send(path, "dispatch", 403, duplicate=True)
    app.state.owner_ingress = endpoint(replace(state.member, incarnation=uuid4()))
    failure = await send(path, "dispatch", 503)
    error = json.loads(failure[1]["body"])["error"]
    assert error["code"] == "owner_unavailable" and not error["retryable"]
    assert not reads and not invoked
    app.state.owner_ingress = endpoint(state.member)
    await send(path, "dispatch", 204)
    await send(path, "dispatch", 409)
    auth.logout(token)
    await send(private, "resolve", 401)
    assert reads == [path] and invoked == [operation]
