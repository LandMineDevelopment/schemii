"""CSV batches for both retained cursors and in-memory results."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
import threading
import csv
import io
import json


def _field(value: object) -> object:
    if value is None:
        return r"\N"
    if isinstance(value, str) and value.lstrip("\\") == "N" and value.startswith("\\"):
        return "\\" + value
    if isinstance(value, (dict, list, tuple, bool)):
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
    return value


def csv_batch(rows: Iterable[Iterable[object]], *, encoded: bool = False) -> bytes:
    """File adapters already encode NULL, blobs and special text on export."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    for row in rows:
        writer.writerow(row if encoded else map(_field, row))
    return buffer.getvalue().encode()


class ConsoleCsvExport(Iterator[bytes]):
    """Own a result lease even before its generator's first iteration."""

    def __init__(self, iterator, release, cancel):
        self._iterator = iterator
        self._release = release
        self._cancel = cancel
        self._iteration_lock = threading.RLock()
        self._signal_lock = threading.RLock()
        self._closed = False
        self._cancelled = False
        self._fetching = False

    def __iter__(self):
        return self

    def __next__(self):
        with self._iteration_lock:
            with self._signal_lock:
                if self._closed or self._cancelled:
                    self.close()
                    raise StopIteration
            try:
                chunk = next(self._iterator)
                with self._signal_lock:
                    if self._cancelled:
                        self.close()
                        raise StopIteration
                return chunk
            except BaseException:
                self.close()
                raise

    def cancel(self):
        # Signalling must not wait for the lock held by a blocked next().
        with self._signal_lock:
            if self._closed or self._cancelled:
                return
            self._cancelled = True
            if self._fetching:
                self._cancel()

    @contextmanager
    def fetching(self, lock):
        # Waiting for another reader must remain interruptible without sending
        # cancellation to that reader's PostgreSQL operation.
        while not lock.acquire(timeout=0.05):
            with self._signal_lock:
                if self._cancelled:
                    yield False
                    return
        try:
            with self._signal_lock:
                accepted = not self._cancelled
                self._fetching = accepted
            yield accepted
        finally:
            with self._signal_lock:
                self._fetching = False
            lock.release()

    def close(self):
        self.cancel()
        with self._iteration_lock:
            with self._signal_lock:
                if self._closed:
                    return
                self._closed = True
            try:
                self._iterator.close()
            finally:
                self._release()
