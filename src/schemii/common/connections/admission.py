"""Shared admission next to local driver limits. No target I/O under ledger locks."""

from __future__ import annotations

from contextlib import contextmanager
from json import dumps
import logging
from typing import TYPE_CHECKING, Iterator

from schemii.common.errors import MetadataStorageUnavailableError

if TYPE_CHECKING:
    from schemii.common.metadata.permits import PermitLedger, Ticket

    from .operations import TargetBinding


class Claims:
    """One independent claim per constrained resource held by an operation."""

    def __init__(
        self, ledger: PermitLedger | None, binding: TargetBinding, *lanes: str
    ):
        self.ledger = ledger
        self._held: list[Ticket] = []
        if ledger is None:
            return
        target = binding.identity.resource
        subject = dumps(
            (target.backend, target.parts, target.generation), separators=(",", ":")
        )
        try:
            for lane in lanes:
                self._held.append(
                    ledger.acquire(lane, actor=binding.actor_id, resource=subject)
                )
        except BaseException:
            self.close()
            raise

    def close(self, confirmed: bool = True) -> None:
        if self.ledger is None:
            return
        while self._held:
            ticket = self._held.pop()
            try:
                self.ledger.finish(ticket, confirmed=confirmed)
            except MetadataStorageUnavailableError:
                # A missing acknowledgement does not license reuse or change
                # the outcome of a write. The owner may need reconciliation.
                logging.getLogger(__name__).warning(
                    "Shared capacity release unconfirmed for operation %s generation %s",
                    ticket.operation,
                    ticket.generation,
                )


@contextmanager
def attached(ledger: PermitLedger | None, binding: TargetBinding) -> Iterator[None]:
    """One synchronous execution. The file provider owns close before unwind."""
    if ledger is None:
        yield
        return
    claim = Claims(ledger, binding, "target")
    try:
        yield
    finally:
        claim.close()
