"""Private Pi transport. Discovery never dispatches provider work."""

from dataclasses import dataclass
from http.client import HTTPException
import json
import os
from pathlib import Path
from random import shuffle
import re
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

from schemii.common.api.errors import ApiProblem

PROTOCOL = 2


@dataclass(frozen=True)
class RuntimeRef:
    route_id: UUID
    boot_id: UUID

    @property
    def identity(self) -> str:
        return f"{PROTOCOL}/{self.route_id}/{self.boot_id}"


def _password() -> str:
    path = os.environ.get("SCHEMII_PI_PASSWORD_FILE", "/run/secrets/opencode_password")
    return Path(path).read_text().strip()


def _unavailable() -> ApiProblem:
    return ApiProblem(
        503,
        "pi_unavailable",
        "No compatible AI runtime is available. Try again shortly.",
    )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _open_private(request, *, timeout):
    # Neither ambient proxies nor HTTP redirects are part of service discovery.
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    return opener.open(request, timeout=timeout)


class PiClient:
    def __init__(
        self,
        url: str,
        secret: str,
        *,
        runtime: RuntimeRef | None = None,
        opener=_open_private,
    ):
        self._url = url.rstrip("/")
        self._secret = secret.strip()
        self.runtime = runtime
        self.open = opener

    @classmethod
    def from_env(cls):
        url = os.environ.get("SCHEMII_PI_PROTOTYPE_URL")
        return cls(url, _password()) if url else None

    def request(self, path, body=None, *, stream=False):
        headers = {
            "Authorization": "Bearer " + self._secret,
            "Content-Type": "application/json",
        }
        if self.runtime:
            headers["X-Schemii-Pi"] = self.runtime.identity
        if stream:
            headers["Accept"] = "application/x-ndjson"
        data = json.dumps(body).encode() if body is not None else None
        return Request(self._url + path, data=data, headers=headers)

    def call(self, path, body=None, *, timeout=10.0):
        try:
            with self.open(self.request(path, body), timeout=timeout) as response:
                raw = response.read(131073)
            if len(raw) > 131072:
                raise ValueError()
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError()
            return result
        except HTTPError as error:
            error.close()
            if error.code == 404:
                raise ApiProblem(
                    404,
                    "pi_login_missing",
                    "This sign-in expired or belongs to another user. Start again.",
                ) from None
            if error.code == 429:
                if path == "/logins":
                    raise ApiProblem(
                        429,
                        "pi_login_capacity",
                        "Too many sign-ins are pending. Cancel one or wait for it to expire.",
                    ) from None
                raise ApiProblem(429, "pi_busy", "This AI runtime is busy.") from None
            if error.code == 409:
                raise _unavailable() from None
            raise ApiProblem(
                502,
                "pi_login_failed",
                "The sign-in service could not complete this request.",
            ) from None
        except (HTTPException, ValueError, OSError):
            raise _unavailable() from None


def _uuid(value) -> UUID:
    if not isinstance(value, str):
        raise ValueError()
    identity = UUID(value)
    if not identity.int or str(identity) != value:
        raise ValueError()
    return identity


def _origin(value, route, rehearsal):
    if not isinstance(value, str):
        raise ValueError()
    if rehearsal:
        if value != f"http://schemii-pi-{route.hex}:4097":
            raise ValueError()
        return value
    if not re.fullmatch(r"https://[a-z0-9.-]+(?::[1-9][0-9]{0,4})?", value):
        raise ValueError()
    if urlsplit(value).port == 0:
        raise ValueError()
    return value


def _compatible(offer, operation, provider_id, model_id):
    if offer["draining"] is not False:
        return False
    if operation != "models":
        lane = "login" if operation == "login" else "work"
        capacity, free = offer["capacity"][lane], offer["available"][lane]
        if (
            type(capacity) is not int
            or type(free) is not int
            or not 0 < free <= capacity
        ):
            return False
    if operation == "turn":
        return (
            isinstance(offer["models"], list)
            and [provider_id, model_id] in offer["models"]
        )
    if operation == "refresh":
        return (
            isinstance(offer["refreshProviders"], list)
            and provider_id in offer["refreshProviders"]
        )
    if operation == "login":
        return provider_id in (None, "openai-codex")
    if operation == "models" and isinstance(offer["models"], list):
        return provider_id is None or any(
            isinstance(row, list) and len(row) == 2 and row[0] == provider_id
            and (model_id is None or row[1] == model_id)
            for row in offer["models"]
        )
    return False


class RuntimePool:
    """A fresh selection for a new attempt. Existing work must resolve its exact boot."""

    def __init__(
        self,
        directory: Path,
        secret: str,
        *,
        private_rehearsal=False,
        opener=_open_private,
    ):
        self._routes = directory / "routes.json"
        self._secret = secret.strip()
        self._rehearsal = private_rehearsal
        self._open = opener

    @classmethod
    def from_env(cls, *, private_rehearsal=False):
        return cls(
            Path(os.environ["SCHEMII_PI_DIRECTORY"]),
            _password(),
            private_rehearsal=private_rehearsal,
        )

    def select(self, operation: str, provider_id=None, model_id=None) -> PiClient:
        if operation not in ("login", "models", "refresh", "turn"):
            raise ValueError("Unknown Pi operation")
        if provider_id == "instance-codex":
            provider_id = "openai-codex"
        return self._find(None, operation, provider_id, model_id)

    def resolve(self, ref: RuntimeRef) -> PiClient:
        return self._find(ref, None, None, None)

    def _find(self, ref, operation, provider_id, model_id):
        try:
            routes = json.loads(self._routes.read_bytes())
        except (ValueError, OSError):
            raise _unavailable() from None
        if not isinstance(routes, dict) or not self._secret:
            raise _unavailable()
        candidates = [str(ref.route_id)] if ref else list(routes)
        shuffle(candidates)
        deadline = monotonic() + 2
        for key in candidates:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                route = _uuid(key)
                origin = _origin(routes[key], route, self._rehearsal)
                probe = PiClient(origin, self._secret, opener=self._open)
                offer = probe.call("/runtime", timeout=min(0.5, remaining))
                if (
                    monotonic() >= deadline
                    or type(offer["protocol"]) is not int
                    or offer["protocol"] != PROTOCOL
                    or offer["routeId"] != key
                ):
                    continue
                runtime = RuntimeRef(route, _uuid(offer["bootId"]))
                if ref is None:
                    if not _compatible(offer, operation, provider_id, model_id):
                        continue
                elif ref != runtime:
                    continue
                return PiClient(
                    origin, self._secret, runtime=runtime, opener=self._open
                )
            except (ApiProblem, KeyError, ValueError, TypeError):
                continue
        raise _unavailable()
