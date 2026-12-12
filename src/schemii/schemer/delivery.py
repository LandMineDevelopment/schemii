"""Request-private preview frames with fail-fast, process-wide admission."""

import asyncio
import json
from contextlib import aclosing, contextmanager
from threading import Lock

MIB = 1024 * 1024
METADATA_BYTES = 8 * MIB


class DeliveryFull(Exception):
    """No reservation is available. The response has not started."""


class DeliveryBudget:
    """Count both tasks and payload space. Never queue behind a slow client."""

    def __init__(self, slots, capacity):
        self.slots = slots
        self.capacity = capacity
        self.active = self.reserved = 0
        self._lock = Lock()

    @contextmanager
    def reserve(self, size):
        with self._lock:
            if self.active >= self.slots or size > self.capacity - self.reserved:
                raise DeliveryFull
            self.active += 1
            self.reserved += size
        try:
            yield
        finally:
            with self._lock:
                self.active -= 1
                self.reserved -= size


PREVIEWS = DeliveryBudget(8, 640 * MIB)
EXPORTS = DeliveryBudget(2, 128 * MIB)


def encode(value):
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        + "\n"
    ).encode()


class Preview:
    """One writer, one reader. The writer never waits for a free queue slot."""

    def __init__(self, source, tiles, limits, page_bytes):
        self.source = source
        max_rows = min(limits["rows"] * tiles, limits["totalRows"])
        row_bytes = min(limits["bytes"] * tiles, limits["totalBytes"])
        # At most one frame per row, one empty page and completion per tile,
        # plus start, execution, error, end and the internal stop sentinel.
        frames = max_rows + 2 * tiles + 5
        self.queue = asyncio.Queue(maxsize=frames)
        self.row_space = row_bytes + 4 * frames
        # Reserve per-frame bookkeeping, cursor lookahead for each statement,
        # the working page, encoding scratch and one assembled frame in send.
        self.size = (
            self.row_space
            + 256 * frames
            + (tiles + 3) * page_bytes
            + 2 * METADATA_BYTES
        )
        self.task = None

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._produce())

    async def _produce(self):
        metadata_space = METADATA_BYTES
        prefix = b""
        try:
            async with aclosing(self.source):
                async for event in self.source:
                    # A cursor's columns are immutable. Store one encoded header
                    # per tile even for a one-row Console page preference.
                    if event["type"] == "rows":
                        if not prefix:
                            header = {
                                key: event[key] for key in ("type", "tileId", "columns")
                            }
                            prefix = encode(header)[:-2] + b',"rows":'
                            metadata_space -= len(prefix)
                        payload = encode(event["rows"])[:-1] + b"}\n"
                        self.row_space -= len(payload)
                    else:
                        prefix = b""
                        payload = encode(event)
                        metadata_space -= len(payload)
                    if (
                        min(self.row_space, metadata_space) < 0
                        or len(prefix) + len(payload) > 20 * MIB
                    ):
                        raise FrameLimit
                    self.queue.put_nowait((prefix, payload))
                    del event, payload
        except FrameLimit:
            failure = {
                "type": "error",
                "tileId": None,
                "code": "report_delivery_limit",
                "message": "The report exceeded the delivery limit. Narrow the report and try again.",
            }
            self.queue.put_nowait((b"", encode(failure)))
            self.queue.put_nowait((b"", encode({"type": "end"})))
        finally:
            self.queue.put_nowait(None)

    async def __aiter__(self):
        self.start()
        while (parts := await self.queue.get()) is not None:
            prefix, payload = parts
            yield prefix + payload if prefix else payload
        self.task.result()

    async def close(self):
        if self.task is None:
            return
        if not self.task.done():
            self.task.cancel()
        await asyncio.wait({self.task})
        while not self.queue.empty():
            self.queue.get_nowait()
        if not self.task.cancelled():
            self.task.result()


class FrameLimit(Exception):
    """An exceptional metadata or batch size exceeds the wire envelope."""
