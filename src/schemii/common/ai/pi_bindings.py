"""App-only directory of live Pi calls. Never hold a cursor across private I/O."""

from contextlib import contextmanager, suppress
from uuid import UUID, uuid4

from schemii.common.ai.credential_lease import CredentialChanged
from schemii.common.ai.pi_pool import RuntimeRef
from schemii.common.ai.turns import current_attempt
from schemii.common.api.errors import ApiProblem
from schemii.common.metadata.membership import MemberRef, MembershipLost
from schemii.common.metadata.permits import Termination, Ticket


def _expired():
    return ApiProblem(
        404, "pi_login_missing", "This sign-in is unavailable. Start a fresh sign-in."
    )


def _stop_claim(client, actor, kind, ticket):
    receipt = client.call(
        "/claims/stop",
        {"operation": kind, "owner": actor, "id": str(ticket)},
        timeout=1,
    )
    return receipt.get("status") == "joined"


@contextmanager
def _claim(client, actor, kind):
    ticket = client.call("/claims", {"owner": actor, "operation": kind})["id"]
    try:
        yield ticket
    except BaseException:
        # No provider work has been sent. Release only after metadata rollback.
        # The short native deadline covers a lost withdrawal acknowledgement.
        with suppress(ApiProblem):
            _stop_claim(client, actor, kind, ticket)
        raise


class PiBindings:
    def __init__(self, pool, turns):
        self.pool, self.turns = pool, turns

    @property
    def member(self):
        return self.turns.permits.owner

    @contextmanager
    def _cursor(self):
        with self.turns.permits.control() as db, db.cursor() as cursor:
            self.member.guard(cursor, role="api", existing=True)
            yield cursor

    def _insert(
        self,
        cursor,
        client,
        kind,
        actor,
        request,
        timeout,
        *,
        lease=None,
        parent=None,
        generation=None,
    ):
        self.member.guard(cursor, role="api", existing=parent is not None)
        owner = self.member.ref
        if parent:
            self.turns.check(cursor, parent)
            cursor.execute(
                "SELECT pi_stopped FROM metadata.ai_attempts WHERE attempt=%s FOR SHARE",
                (parent.id,),
            )
            if cursor.fetchone()["pi_stopped"]:
                raise CredentialChanged()
        storage: tuple
        if lease:
            storage = (
                lease.owner,
                lease.credential_id,
                lease.provider_id,
                lease.generation,
                lease.attempt,
            )
        elif kind == "login":
            # The caller has pinned this actor's one sign-in generation.
            cursor.execute(
                """SELECT count(*) AS active FROM metadata.pi_calls
                WHERE actor=%s AND operation='login' AND NOT joined""",
                (actor,),
            )
            if cursor.fetchone()["active"] >= 4:
                raise ApiProblem(
                    429,
                    "pi_login_capacity",
                    "Too many sign-ins are pending. Wait for cleanup to finish.",
                )
            storage = (actor, "codex-prototype", "openai-codex", generation, None)
        else:
            storage = (None, None, None, None, None)
        cursor.execute(
            """
            INSERT INTO metadata.pi_calls
            (id, operation, actor, deployment_id, epoch, app_route, app_boot, pi_route, pi_boot,
             parent, turn_id, credential_owner, credential_id, provider, generation, exchange, deadline, next_probe)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                    clock_timestamp()+%s*interval '1 second', clock_timestamp()+%s*interval '1 second')
        """,
            (
                request,
                kind,
                actor,
                owner.deployment_id,
                owner.epoch,
                owner.route_id,
                owner.incarnation,
                client.runtime.route_id,
                client.runtime.boot_id,
                parent.id if parent else None,
                parent.turn if parent else None,
                *storage,
                timeout,
                timeout,
            ),
        )

    def exchange(self, actor, lease, kind, *, timeout=10, turn=None, model=None):
        if lease.owner is not None and lease.owner != actor:
            raise CredentialChanged()
        parent = current_attempt.get() if kind == "turn" else None
        if kind == "turn" and (
            parent is None or (parent.actor, parent.turn) != (actor, turn)
        ):
            raise MembershipLost("A running turn is required")
        client = self.pool.select(kind, lease.provider_id, model)
        with _claim(client, actor, kind) as ticket:
            request = UUID(ticket)

            def bind(cursor):
                self._insert(
                    cursor,
                    client,
                    kind,
                    actor,
                    request,
                    timeout + 5,
                    lease=lease,
                    parent=parent,
                )

            lease.dispatch(timeout, bind=bind)
        return client, request

    def finish(self, cursor, reference, request):
        self.member.guard(cursor, role="api", existing=True)
        parent = current_attempt.get()
        if parent:
            self.turns.check(cursor, parent)
        cursor.execute(
            """
            DELETE FROM metadata.pi_calls
             WHERE id=%s AND app_boot=%s AND pi_route=%s AND pi_boot=%s AND deadline>clock_timestamp()
             RETURNING NOT stopping AS admitted
        """,
            (
                request,
                self.member.ref.incarnation,
                reference.route_id,
                reference.boot_id,
            ),
        )
        row = cursor.fetchone()
        if not row:
            raise CredentialChanged()
        return row["admitted"]

    def publish(self, client, request, lease, event):
        self.pool.resolve(client.runtime)
        lease.publish(event, finish=lambda c: self.finish(c, client.runtime, request))

    def models(self, actor, provider=None, model=None):
        client = self.pool.select("models", provider, model)
        request = uuid4()
        with self._cursor() as c:
            self._insert(c, client, "models", actor, request, 15)
        models = client.call("/models")["models"]
        self.pool.resolve(client.runtime)
        with self._cursor() as c:
            if not self.finish(c, client.runtime, request):
                raise CredentialChanged()
        return models

    def _login(self, cursor, actor, handle, *, closing=False):
        self.member.guard(cursor, role="api", existing=True)
        try:
            request = UUID(handle)
        except ValueError:
            raise _expired() from None
        cursor.execute(
            """
            SELECT * FROM metadata.pi_calls WHERE id=%s AND operation='login' AND actor=%s
              AND deployment_id=%s AND epoch=%s AND (%s OR (deadline>clock_timestamp() AND NOT stopping))
             FOR UPDATE
        """,
            (
                request,
                actor,
                self.member.ref.deployment_id,
                self.member.ref.epoch,
                closing,
            ),
        )
        row = cursor.fetchone()
        if not row:
            raise _expired()
        if closing:
            # Installation locks the same ticket. Fence it before contacting Pi,
            # even if the provider deadline passed or the runtime disappeared.
            cursor.execute(
                "UPDATE metadata.pi_calls SET stopping=true,next_probe=clock_timestamp() WHERE id=%s",
                (request,),
            )
        return row

    def install(self, actor, handle, store, reply):
        def guard(c):
            try:
                self._login(c, actor, handle)
            except ApiProblem:
                return False
            return True

        return store.install(
            actor,
            "codex-prototype",
            "openai-codex",
            reply["credential"],
            reply["generation"],
            guard=guard,
        )

    def call(self, path, body=None):
        # Only the login HTTP boundary uses this compatibility surface.
        if path == "/health":
            return self.pool.select("models").call("/health")
        actor = body["owner"]
        if path == "/logins":
            client = self.pool.select("login")
            with _claim(client, actor, "login") as ticket, self._cursor() as c:
                c.execute(
                    """SELECT 1 FROM metadata.ai_credentials WHERE owner_id=%s
                       AND credential_id='codex-prototype' AND provider_id='openai-codex'
                       AND generation=%s FOR UPDATE""",
                    (actor, body["generation"]),
                )
                if not c.fetchone():
                    raise _expired()
                self._insert(
                    c,
                    client,
                    "login",
                    actor,
                    UUID(ticket),
                    600,
                    generation=body["generation"],
                )
            reply = client.call(path, {**body, "operationId": ticket})
        elif path in ("/logins/status", "/logins/cancel"):
            ticket = body["id"]
            with self._cursor() as c:
                row = self._login(c, actor, ticket, closing=path == "/logins/cancel")
            if path == "/logins/cancel":
                if not self._signal(row):
                    raise ApiProblem(
                        503,
                        "pi_stop_pending",
                        "Sign-in stopped here. Provider cleanup is unconfirmed.",
                    )
                return {"status": "cancelled"}
            try:
                client = self.pool.resolve(RuntimeRef(row["pi_route"], row["pi_boot"]))
                reply = client.call(path, body)
            except ApiProblem:
                raise _expired() from None
        else:
            raise ValueError("Unknown sign-in operation")
        self.pool.resolve(client.runtime)
        with self._cursor() as c:
            row = self._login(c, actor, ticket)
            if (
                reply.get("id"),
                reply.get("generation"),
                reply.get("credentialId"),
            ) != (str(row["id"]), row["generation"], "codex-prototype"):
                raise _expired()
            c.execute(
                """UPDATE metadata.pi_calls SET deadline=LEAST(deadline,to_timestamp(%s / 1000.0)),
                     next_probe=LEAST(next_probe,to_timestamp(%s / 1000.0))
                     WHERE id=%s AND to_timestamp(%s / 1000.0)>clock_timestamp()
                     RETURNING deadline""",
                (reply["expiresAt"], reply["expiresAt"], row["id"], reply["expiresAt"]),
            )
            if not c.fetchone():
                raise _expired()
        return reply

    def stop(self, request):
        with self._cursor() as c:
            c.execute(
                """UPDATE metadata.pi_calls SET stopping=true,next_probe=clock_timestamp()
                       WHERE id=%s AND deployment_id=%s AND epoch=%s RETURNING *""",
                (request, self.member.ref.deployment_id, self.member.ref.epoch),
            )
            row = c.fetchone()
        return not row or self._signal(row)

    def cancel(self, actor, turn):
        with self._cursor() as c:
            c.execute(
                """UPDATE metadata.ai_attempts SET pi_stopped=true
                        WHERE actor=%s AND turn_id=%s RETURNING attempt""",
                (actor, turn),
            )
            attempts = [r["attempt"] for r in c.fetchall()]
            c.execute(
                """UPDATE metadata.pi_calls SET stopping=true,next_probe=clock_timestamp()
                WHERE actor=%s AND turn_id=%s AND parent IS NOT NULL
                  AND (parent=ANY(%s::uuid[]) OR stopping)
                  AND deployment_id=%s AND epoch=%s RETURNING *""",
                (
                    actor,
                    turn,
                    attempts,
                    self.member.ref.deployment_id,
                    self.member.ref.epoch,
                ),
            )
            calls = c.fetchall()
        return all([self._signal(row) for row in calls])

    def _signal(self, row):
        # A missing runtime never establishes termination. A matching live boot
        # can attest that its one-use ticket has retired, even before dispatch.
        if not row["joined"] and row["operation"] != "models":
            try:
                client = self.pool.resolve(RuntimeRef(row["pi_route"], row["pi_boot"]))
                if not _stop_claim(client, row["actor"], row["operation"], row["id"]):
                    return False
            except ApiProblem:
                return False
        with self._cursor() as c:
            # A cancelled exchange can still return a rotated credential. Keep
            # the terminal publication fence until the original deadline.
            c.execute(
                """UPDATE metadata.pi_calls SET joined=true,
                    next_probe=GREATEST(deadline,clock_timestamp()+interval '10 seconds')
                 WHERE id=%s AND pi_boot=%s AND stopping""",
                (row["id"], row["pi_boot"]),
            )
            blocked = None
            if row["parent"]:
                # Only reclaim a blocked slot following the original app's
                # completed join. A dead app can still own a separate tool.
                c.execute(
                    """SELECT g.generation FROM metadata.permit_grants g
                    WHERE g.lane='ai-turn' AND g.blocked AND g.operation=%s AND g.incarnation=%s
                    AND NOT EXISTS (SELECT 1 FROM metadata.ai_attempts WHERE attempt=g.operation)
                    AND NOT EXISTS (SELECT 1 FROM metadata.pi_calls WHERE parent=g.operation AND NOT joined)""",
                    (row["parent"], row["app_boot"]),
                )
                blocked = c.fetchone()
            if not blocked:
                c.execute(
                    """DELETE FROM metadata.pi_calls WHERE id=%s AND joined AND
                    (operation IN ('models','login') OR deadline<=clock_timestamp())""",
                    (row["id"],),
                )
        if blocked:
            app = MemberRef(
                row["deployment_id"], row["epoch"], row["app_route"], row["app_boot"]
            )
            ticket = Ticket(app, row["parent"], blocked["generation"])
            try:
                self.turns.permits.reconcile(
                    ticket, lambda identity: Termination(identity, "terminated")
                )
            except MembershipLost:
                # Leave the evidence available to a holder of the capacity role.
                pass
        return True

    def reap(self):
        with self._cursor() as c:
            c.execute(
                """WITH due AS (
                SELECT id FROM metadata.pi_calls
                WHERE deployment_id=%s AND epoch=%s AND next_probe<=statement_timestamp()
                ORDER BY next_probe LIMIT 4 FOR UPDATE SKIP LOCKED)
                UPDATE metadata.pi_calls p SET stopping=true,next_probe=clock_timestamp()+interval '10 seconds'
                FROM due WHERE p.id=due.id RETURNING p.*""",
                (self.member.ref.deployment_id, self.member.ref.epoch),
            )
            page = c.fetchall()
        for row in page:
            self._signal(row)
