"""Immutable target evidence shared by dispatch and private owner redemption."""

from dataclasses import dataclass
from hashlib import sha256
import json

from .operations import OperationPlacement


@dataclass(frozen=True)
class Action:
    plan: OperationPlacement
    path: str
    revisions: tuple[str | int, ...] = ()
    method: str = "POST"
    query: bytes = b""

    def evidence(self) -> bytes:
        p = self.plan
        i = p.binding.identity
        need = p.requirement
        # Include the operator's target revision and every authorization version,
        # never the submitted document, SQL, mount, host or browser credentials.
        return sha256(
            json.dumps(
                [
                    self.method,
                    self.path,
                    self.query.hex(),
                    self.revisions,
                    p.binding.actor_id,
                    p.binding.product,
                    i.profile_id,
                    i.owner_id,
                    i.revision,
                    p.role_id,
                    p.grant_revision,
                    p.primary.value,
                    need.resource.backend,
                    need.resource.parts,
                    need.resource.generation,
                    need.profile_version,
                    need.locality.value,
                    sorted(x.value for x in need.operations),
                    sorted(x.value for x in need.traits),
                ],
                separators=(",", ":"),
            ).encode()
        ).digest()
