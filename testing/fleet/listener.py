"""Host-side HTTPS transport and cross-app cancellation checks."""

from contextlib import contextmanager
from http.client import HTTPSConnection, IncompleteRead
from http.cookies import SimpleCookie
import json
import re
from secrets import token_hex
import ssl
from time import monotonic, sleep
from urllib.parse import urlsplit

from report import await_record, check, emit, fingerprint, save, stage

API = "/api/v1"
CONTROLS = "/common/query-controls"


def port(origin):
    value = urlsplit(origin)
    check(
        value.scheme == "https"
        and value.hostname == "localhost"
        and value.port
        and 1024 <= value.port <= 65535
        and value.port != 8001
        and origin == f"https://localhost:{value.port}",
        "invalid_listener",
    )
    return value.port


class Client:
    def __init__(self, state, origins, *, placement=True):
        self.placement = placement
        self.origins = origins
        self.ssl = ssl.create_default_context(cafile=str(state / "localhost.crt"))
        self.cookie = ""
        self.evidence = state / "evidence"
        self.calls = 0

    @contextmanager
    def request(
        self,
        method,
        path,
        data=None,
        *,
        listener=0,
        status=200,
        trace=None,
        control=None,
    ):
        origin = self.origins[listener]
        headers = {"Origin": origin, "Referer": origin + "/", "Connection": "close"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        if trace:
            headers["X-Schemii-Proof"] = trace
        if control:
            headers["Query-Control"] = control
        payload = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(data).encode()
        conn = HTTPSConnection("localhost", port(origin), timeout=6, context=self.ssl)
        try:
            self.calls += 1
            conn.request(method, API + path, body=payload, headers=headers)
            with conn.getresponse() as response:
                check(
                    response.status
                    in (status if isinstance(status, tuple) else (status,)),
                    "http_" + str(response.status),
                )
                if path == "/auth/login":
                    jar = SimpleCookie(response.getheader("Set-Cookie"))
                    value = jar["schemii_session"]
                    check(
                        value["secure"] and value["httponly"] and value.value,
                        "invalid_session",
                    )
                    self.cookie = value.OutputString(attrs=[])
                    check(
                        response.getheader("X-Schemii-Placement")
                        == ("1" if self.placement else None),
                        "routing_not_advertised",
                    )
                yield response
        finally:
            conn.close()

    def api(self, *args, **options):
        with self.request(*args, **options) as response:
            raw = response.read(2**20 + 1)
            check(len(raw) <= 2**20, "response_limit")
            return json.loads(raw) if raw else None

    def login(self, login):
        self.cookie = ""
        who = self.api("POST", "/auth/login", login)
        for i in range(len(self.origins)):
            me = self.api("GET", "/auth/me", listener=i)
            check(me == who, "session_disagrees")
        return who["user"]["id"]

    def select(self, purpose, key, item=None, *, direct=False):
        selector = dict(purpose=purpose, resource=key)
        if item is not None:
            selector["item"] = item
        value = self.api(
            "POST", "/common/placements", selector, status=204 if direct else 201
        )
        if direct:
            check(value is None, "unexpected_owner")
            return None
        receipt = value["reservation"]
        check(re.fullmatch("[a-f0-9]{32}", receipt), "bad_reservation")
        return receipt

    def routed(self, purpose, key, item=None, **options):
        reservation = self.select(purpose, key, item)
        return self.api("POST", dispatch(reservation), listener=-1, **options)

    def backends(self, *markers, split=None):
        # Only opaque proof nonces and upstream addresses from this disposable project.
        end = monotonic() + 1.5
        while True:
            matches = {}
            for path in self.evidence.glob("ingress-*.log"):
                for line in path.read_text().splitlines():
                    if not line or line.split()[0] not in markers:
                        continue
                    marker, address, status = line.split()
                    check(
                        marker not in matches
                        and re.fullmatch(r"[0-9.]+:8000", address)
                        and status in {"200", "201"},
                        "ambiguous_upstream",
                    )
                    matches[marker] = path.name, address
            if len(matches) == len(markers):
                if split:
                    first = {matches[m][0] for m in markers[:split]}
                    last = {matches[m][0] for m in markers[split:]}
                    check(
                        len(first) == len(last) == 1
                        and (first != last) == (len(self.origins) > 1),
                        "ingress_mismatch",
                    )
                return [matches[m][1] for m in markers]
            check(monotonic() < end, "missing_ingress_trace")
            sleep(0.03)


def dispatch(reservation):
    return f"/common/operations/{reservation}/dispatch"


def pressure(client):
    stage("socket-pressure")
    save(client.evidence, "begin", {})
    try:
        held = await_record(client.evidence, "held", seconds=10)
        failure = client.api("GET", "/auth/me", status=503)
        code = failure["error"]["code"]
        # Direct PostgreSQL refusal at login can surface before libpq has
        # a SQLSTATE. Demand the documented retryable 503 in either case.
        check(
            code in ("metadata_capacity_exceeded", "metadata_storage_unavailable")
            and failure["error"]["retryable"] is True,
            "capacity_signal",
        )
        check(client.api("GET", "/readiness", listener=-1)["ready"], "lost_readiness")
    finally:
        save(client.evidence, "release", {})
    check(await_record(client.evidence, "freed") == held, "socket_cleanup")
    check(client.api("GET", "/auth/me")["is_admin"], "session_lost")
    emit(ordinary=held["ordinary"], statusCode=503, recovered=True, code=code)


def stop_csv(client, dash, index):
    key = dash["id"]
    path = "/schemer/dashboards/" + key + "/tiles/detail/export"
    # Exercise three independent balanced operations through one listener.
    marks = [token_hex(16) for _ in range(3)]
    control = client.api(
        "POST",
        CONTROLS,
        dict(method="POST", path=API + path),
        listener=index,
        status=201,
        trace=marks[0],
    )["id"]
    with client.request(
        "POST",
        path,
        dict(expectedRevision=dash["revision"]),
        listener=index,
        control=control,
        trace=marks[1],
    ) as response:
        check(
            response.getheader("Content-Type", "").startswith("text/csv")
            and response.chunked,
            "unbounded_stream",
        )
        header = response.readline(512)
        row = response.readline(512)
        check(
            header.strip() == b"Data.id,Data.title" and row.count(b",") == 1,
            "csv_not_started",
        )
        stopped = monotonic()
        reply = client.api(
            "DELETE", CONTROLS + "/" + control, listener=index, trace=marks[2]
        )
        check(reply["state"] in ("requested", "confirmed"), "late_stop")
        try:
            response.read()
        except IncompleteRead:
            pass
        else:
            check(False, "successful_partial_csv")
    end = monotonic() + 3
    while True:
        status = client.api("GET", CONTROLS + "/" + control, listener=-1)["state"]
        if status == "confirmed":
            break
        if status in ("completed", "unconfirmed"):
            emit(stopState=status)
        check(status == "requested" and monotonic() < end, "stop_unconfirmed")
        sleep(0.04)
    emit(stopMs=round(1000 * (monotonic() - stopped)), state=status)
    return fingerprint(control), client.backends(*marks)


def transfer(client, dash, n):
    stage("stop-export")
    client.select("tile.export", dash["id"], "detail", direct=True)
    receipts = []
    # A concurrent readiness poll may consume a load-balancer turn. Each
    # additional observation has its own export and one-use control.
    for i in range(4):
        receipt, nodes = stop_csv(client, dash, i % len(client.origins))
        receipts.append(receipt)
        if len(set(nodes)) == min(n, 3) and (n == 1 or nodes[1] != nodes[2]):
            emit(stopped=len(receipts), distinctApps=len(set(nodes)), completeFrames=0)
            return receipts
    check(False, "insufficient_app_diversity")
