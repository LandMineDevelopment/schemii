"""The local limit controls workers, never the number of accepted jobs."""

from random import uniform
from threading import Event, Lock, Thread
import logging

from .claims import Scan


class Workers:
    def __init__(self, slots, run, scan):
        if type(slots) is not int or slots < 0:
            raise ValueError("Invalid bulk worker count")
        self.slots = slots
        self.run = run
        self.scan = scan
        self.stop = Event()
        self.wake = Event()
        self.lock = Lock()
        self.threads: list[Thread] = []

    def start(self):
        with self.lock:
            if self.threads or self.stop.is_set():
                return
            for _ in range(self.slots):
                thread = Thread(target=self._work, name="bulk-worker", daemon=True)
                thread.start()
                self.threads.append(thread)

    def _work(self):
        page = Scan()
        while not self.stop.is_set():
            try:
                claim = self.scan(page)
                if claim:
                    self.run(claim)
                    continue
            except Exception as error:
                # A failed claim may have committed. Leave it fenced for recovery.
                logging.getLogger(__name__).warning(
                    "Bulk worker interrupted (%s)", type(error).__name__
                )
            self.wake.wait(uniform(0.25, 0.75))
            self.wake.clear()

    def drain(self):
        self.stop.set()
        self.wake.set()

    def close(self):
        self.drain()
        with self.lock:
            for thread in self.threads:
                thread.join()
