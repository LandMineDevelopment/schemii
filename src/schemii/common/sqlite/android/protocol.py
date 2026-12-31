"""SQLite owner v1. Both ends validate the same transcript, without opening files.

One serialized I/O loop per endpoint. Native work runs outside the loop. A
protocol failure retires the epoch; the host must close the stream and drain.
No success or failure on this channel is a durable commit acknowledgement.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from time import CLOCK_BOOTTIME, clock_gettime_ns
from typing import TYPE_CHECKING, Literal, cast

from .fields import digest, fields, integer, require, resource
from .frames import MAX_FRAME, ProtocolError, decode_frame, encode_frame
from .operations import DocumentCheck, validate_args, validate_result
from .version import CONTRACT

if TYPE_CHECKING:
    from schemii.common.connections.owner_handoff import OwnerBinding

Verb = Literal["OPEN_READ", "CALL", "NEXT", "PLAN", "MUTATE", "VALIDATE_DESIGN"]
DATA = frozenset({"OPEN_READ", "CALL", "NEXT", "PLAN", "MUTATE", "VALIDATE_DESIGN"})
ERRORS = frozenset(
    {
        "DENIED",
        "STALE",
        "BUSY",
        "INVALID",
        "UNAVAILABLE",
        "LIMIT",
        "CANCELLED",
        "TIMEOUT",
        "BACKUP_REQUIRED",
        "UNCERTAIN",
    }
)
MAX_PENDING = 64
MAX_HANDLES = 128
HEARTBEAT_MS = 5000
EXPIRE_MS = 15000


def elapsed_ms() -> int:
    return clock_gettime_ns(CLOCK_BOOTTIME) // 1_000_000


def _unsupported(kind: str, document: dict) -> None:
    # A domain codec must be installed by the pinned build, never by the peer.
    raise ProtocolError("Missing owner document codec")


@dataclass(frozen=True, slots=True, repr=False)
class Bootstrap:
    """Facts supplied by the verified APK, never negotiated from peer input."""

    installation: str
    release: str
    epoch: str
    client_nonce: str
    owner_nonce: str

    def __post_init__(self) -> None:
        randoms = (self.epoch, self.client_nonce, self.owner_nonce)
        require(all(map(digest, (*randoms, self.installation, self.release))))
        require(len(set(randoms)) == 3)

    def hello(self) -> dict:
        return dict(
            installation=self.installation,
            release=self.release,
            contract=CONTRACT,
            clientNonce=self.client_nonce,
            ownerNonce=self.owner_nonce,
        )


@dataclass(frozen=True, slots=True, repr=False)
class Request:
    _boot: Bootstrap
    seq: int
    op: str
    handle: str | None
    deadline_ms: int
    permit: str | None
    _payload: bytes = field(repr=False)

    @property
    def args(self) -> dict:
        # Do not retain mutable documents across admission, queueing or delivery.
        return decode_frame(self._payload)

    def binding(self) -> OwnerBinding:
        from schemii.common.connections.owner_handoff import OwnerBinding

        require(self.op in DATA)
        return OwnerBinding(
            self._boot.installation,
            self._boot.epoch,
            self.seq,
            self.handle,
            cast(Verb, self.op),
            sha256(self._payload[4:]).hexdigest(),
            self.deadline_ms,
        )


# Timeouts during lease/connection transitions are fatal. For ordinary work
# the sequence can be retired without discarding the rest of the channel.
_TIMED = DATA | {"CANCEL", "INSPECT", "VERIFY", "PING"}


class ExpiredReply(TimeoutError):
    """Never deliver the late payload. Close any returned handle without using it."""

    def __init__(self, request: Request, retired_handle: str | None):
        super().__init__("Owner deadline elapsed")
        self.outcome = "UNCERTAIN" if request.op == "MUTATE" else "TIMEOUT"
        self.retired_handle = retired_handle


class Transcript:
    """One per endpoint, used on both sides of the same authenticated stream.

    Record outbound frames before sending and inbound frames before handing
    them to the executor. An accepted request is still *untrusted* until the
    executor consumes its permit and rechecks the live scope. Control frames
    need the APK's own installation lease. Only that host owns native handles.
    """

    def __init__(
        self,
        boot: Bootstrap,
        *,
        owner: bool,
        documents: DocumentCheck = _unsupported,
        clock: Callable[[], int] = elapsed_ms,
    ):
        self.boot, self.documents, self.clock = boot, documents, clock
        self.owner = owner
        self.pending: dict[int, Request] = {}
        self.handles: dict[str, tuple[str, int]] = {}
        self.capabilities: frozenset[str] = frozenset()
        self.phase = "new"
        self.last_seq = 0
        self.last_seen = clock()

    def invalidate(self) -> None:
        self.phase = "closed"
        self.pending.clear()
        self.handles.clear()

    def check(self, request: Request | None = None) -> None:
        now = self.clock()
        if self.phase == "closed" or now - self.last_seen >= EXPIRE_MS:
            self.invalidate()
            raise ProtocolError("Expired owner connection")
        if request is not None:
            require(self.pending.get(request.seq) is request)
            if now >= request.deadline_ms:
                raise TimeoutError("Owner deadline elapsed")

    def _operation(self, op: str, handle: str | None, args: dict) -> None:
        if self.phase == "new":
            require(op == "HELLO" and not self.pending and args == self.boot.hello())
            return
        require(op != "HELLO")
        if op == "PING":
            fields(args)
            return
        if op == "VALIDATE_DESIGN":
            require(self.phase in ("ready", "serving"))
            validate_args(op, args, self.documents)
            return
        if op == "ACQUIRE":
            require(
                self.phase == "ready" and all(r.op != op for r in self.pending.values())
            )
            fields(args, "store", "pin")
            require(digest(args["store"]) and digest(args["pin"]))
            return
        if op == "CANCEL":
            fields(args, "seq")
            seq = args["seq"]
            if seq is not None:
                require(integer(seq) and seq <= self.last_seq)
                if seq in self.pending:
                    target = self.pending[seq]
                    require(target.handle == handle and target.op in DATA)
                else:
                    require(self.owner)
            else:
                require(handle is not None and (self.owner or handle in self.handles))
            return
        if handle is None or self.phase not in ("serving", "draining", "drained"):
            raise ProtocolError("Invalid owner handle")
        kind, _ = self.handles.get(handle, ("", 0))
        if op == "CLOSE":
            fields(args)
            require(
                kind != "store"
                and all(
                    r.handle != handle or r.op == "CANCEL"
                    for r in self.pending.values()
                )
            )
            return
        if op == "RELEASE":
            fields(args)
            require(
                self.phase == "drained" and kind == "store" and len(self.handles) == 1
            )
            require(all(r.op == "PING" for r in self.pending.values()))
            return
        require(self.phase == "serving")
        expected = "plan" if op == "PLAN" else "cursor" if op == "NEXT" else "store"
        if op == "CALL":
            require(kind not in ("", "store", "cursor", "plan"))
        else:
            require(kind == expected)
        if op == "DRAIN":
            fields(args)
            return
        require(all(r.handle != handle for r in self.pending.values()))
        if op == "INSPECT":
            fields(args, "purpose")
            require(args["purpose"] in ("inventory", "handoff"))
        elif op == "VERIFY":
            fields(args, "resource", "evidence")
            require(resource(args["resource"]) and digest(args["evidence"]))
        else:
            require(op in self.capabilities)
            validate_args(op, args, self.documents)
            if op == "CALL":
                require(kind == args["method"])

    def _header(self, message: dict) -> int:
        self.check()
        require(integer(message["v"], 1, 1) and message["epoch"] == self.boot.epoch)
        seq = message["seq"]
        require(integer(seq))
        return seq

    def issue(
        self,
        op: str,
        args: dict,
        deadline_ms: int,
        *,
        handle: str | None = None,
        authorize: Callable[[OwnerBinding], str] | None = None,
    ) -> bytes:
        """Prepare a client frame. Never reuse a sequence after a failed handoff."""
        require(not self.owner)
        message = dict(
            v=1,
            epoch=self.boot.epoch,
            seq=self.last_seq + 1,
            op=op,
            handle=handle,
            deadlineMs=deadline_ms,
            permit=None,
            args=args,
        )
        request = self._stage(message)
        if op in DATA:
            if authorize is None:
                raise PermissionError
            # Burn the sequence even on a failed checkout or lost acknowledgement.
            self.last_seq = request.seq
            permit = authorize(request.binding())
            require(digest(permit))
            request = replace(request, permit=permit)
            message.update(permit=permit, args=request.args)
        frame = encode_frame(message)
        self._record(request)
        return frame

    def request(self, message: dict) -> Request | bytes:
        """Return work to dispatch or a complete control reply to send directly."""
        try:
            require(self.owner)
            request = self._stage(message)
            require(
                digest(request.permit) if request.op in DATA else request.permit is None
            )
            self._record(request)
            self.last_seen = self.clock()
            if self.last_seen >= request.deadline_ms:
                return self.answer(request, error="TIMEOUT")
            if request.op == "CANCEL":
                # A finished reply can cross an already issued stop. Never
                # redirect a late stop to a different operation on that handle.
                target = request.args["seq"]
                if (
                    request.handle not in self.handles
                    if target is None
                    else target not in self.pending
                ):
                    return self.answer(request, error="STALE")
            return request
        except (ValueError, KeyError, TypeError, TimeoutError):
            self.invalidate()
            raise ProtocolError("Invalid owner request") from None

    def _stage(self, message: dict) -> Request:
        fields(
            message, "v", "epoch", "seq", "op", "handle", "deadlineMs", "permit", "args"
        )
        seq = self._header(message)
        require(seq > self.last_seq and len(self.pending) < MAX_PENDING)
        op, handle = message["op"], message["handle"]
        args, deadline = message["args"], message["deadlineMs"]
        require(type(op) is str and type(args) is dict and integer(deadline))
        if op == "CANCEL":
            require(handle is None or digest(handle))
        else:
            absent = op in ("HELLO", "PING", "ACQUIRE", "VALIDATE_DESIGN")
            require(handle is None if absent else digest(handle))
        if not self.owner and self.clock() >= deadline:
            raise TimeoutError
        self._operation(op, handle, args)
        if op in ("NEXT", "CALL", "PLAN") and handle:
            require(deadline <= self.handles[handle][1])
        payload = encode_frame(args)
        require(
            sum(len(r._payload) for r in self.pending.values()) + len(payload)
            <= 2 * MAX_FRAME
        )
        return Request(self.boot, seq, op, handle, deadline, message["permit"], payload)

    def _record(self, request: Request) -> None:
        self.check()
        if self.clock() >= request.deadline_ms and not (
            self.owner and request.op in _TIMED
        ):
            raise TimeoutError
        if request.op == "DRAIN":
            self.phase = "draining"
        self.pending[request.seq] = request
        self.last_seq = request.seq

    def _handle(self, result: dict, kind: str, expiry: int) -> None:
        key = result["handle"]
        require(
            digest(key) and key not in self.handles and len(self.handles) < MAX_HANDLES
        )
        self.handles[key] = kind, expiry

    def _result(self, request: Request, result: dict) -> None:
        op, handle = request.op, request.handle
        if op == "HELLO":
            require(result == self.boot.hello())
            self.phase = "ready"
        elif op == "ACQUIRE":
            fields(result, "handle", "store", "pin", "backup", "operations")
            args = request.args
            require(result["store"] == args["store"] and result["pin"] == args["pin"])
            require(result["backup"] is None or digest(result["backup"]))
            choices = result["operations"]
            require(
                type(choices) is list and all(type(item) is str for item in choices)
            )
            require(len(set(choices)) == len(choices) and set(choices) <= DATA)
            self.capabilities = frozenset(choices)
            self._handle(result, "store", 0)
            self.phase = "serving"
        elif op in ("INSPECT", "VERIFY"):
            require(
                self.documents("inventory" if op == "INSPECT" else "evidence", result)
                is None
            )
        elif op in DATA:
            validate_result(op, request.args, result, self.documents)
            if op == "OPEN_READ":
                self._handle(result, request.args["purpose"], request.deadline_ms)
            elif op == "CALL" and "handle" in result:
                self._handle(result, "cursor", request.deadline_ms)
        else:
            fields(result)
            if op == "CLOSE" and handle:
                self.handles.pop(handle, None)
            if op == "DRAIN":
                # Never acknowledge quiescence ahead of an outstanding borrower.
                require(
                    all(
                        r.op not in DATA | {"INSPECT", "VERIFY"}
                        for r in self.pending.values()
                    )
                )
                self.phase = "drained"
            if op == "RELEASE":
                self.invalidate()

    def answer(
        self, request: Request, *, result: dict | None = None, error: str | None = None
    ) -> bytes:
        """Validate and retire a reply before sending any of its bytes."""
        require(self.owner)
        self.check()
        require(self.pending.get(request.seq) is request)
        if self.clock() >= request.deadline_ms:
            result, error = None, "TIMEOUT"
        if request.op == "MUTATE" and error == "TIMEOUT":
            error = "UNCERTAIN"
        message = dict(
            v=1,
            epoch=self.boot.epoch,
            seq=request.seq,
            status="ok" if error is None else "error",
            result=result,
            error=error,
        )
        frame = encode_frame(message)
        try:
            self._reply(message)
        except ExpiredReply as late:
            # Encoding or result validation may itself consume the last tick.
            if late.retired_handle:
                self.handles.pop(late.retired_handle, None)
            return encode_frame(
                dict(message, status="error", error=late.outcome, result=None)
            )
        return frame

    def reply(self, message: dict) -> Request:
        require(not self.owner)
        return self._reply(message)

    def _reply(self, message: dict) -> Request:
        try:
            fields(message, "v", "epoch", "seq", "status", "result", "error")
            seq = self._header(message)
            request = self.pending[seq]
            error, result = message["error"], message["result"]
            if message["status"] == "ok":
                require(error is None and type(result) is dict)
                self._result(request, result)
            else:
                require(message["status"] == "error" and result is None)
                require(type(error) is str and error in ERRORS)
                require(error != "UNCERTAIN" or request.op == "MUTATE")
                require(error != "BACKUP_REQUIRED" or request.op in ("MUTATE", "PLAN"))
                if request.op in ("HELLO", "DRAIN"):
                    self.invalidate()
            self.pending.pop(seq, None)
            now = self.clock()
            if not self.owner:
                self.last_seen = now
            if now >= request.deadline_ms:
                require(request.op in _TIMED)
                allocated = (
                    result.get("handle")
                    if result and request.op in ("OPEN_READ", "CALL")
                    else None
                )
                raise ExpiredReply(request, allocated)
            return request
        except ExpiredReply:
            raise
        except (ValueError, KeyError, TypeError, TimeoutError):
            self.invalidate()
            raise ProtocolError("Invalid owner reply") from None
