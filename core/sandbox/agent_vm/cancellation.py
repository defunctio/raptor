"""Stop only the active VM channels belonging to one review batch."""

from __future__ import annotations

import contextlib
import socket
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextvars import ContextVar

_current: ContextVar[ReviewBatch | None] = ContextVar("review_batch", default=None)


class ReviewBatch:
    """Bind a batch to its worker threads without changing dispatch callbacks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._channels: set[socket.socket] = set()
        self.failure: BaseException | None = None

    def cancel(self, error: BaseException) -> None:
        with self._lock:
            if self.failure is not None:
                return
            self.failure = error
            for channel in self._channels:
                # Wake recv, sendall and the relay selector. The owning
                # worker still performs normal teardown and token settlement.
                with contextlib.suppress(OSError):
                    channel.shutdown(socket.SHUT_RDWR)

    def check(self) -> None:
        if self.failure is not None:
            raise CancelledError

    def run(self, work: Callable):
        token = _current.set(self)
        try:
            self.check()
            return work()
        except BaseException as exc:
            # Stop before this pool thread can take another queued review.
            # Ordinary item errors still follow the dispatcher's policy.
            if not isinstance(exc, Exception) or isinstance(exc, SystemExit):
                self.cancel(exc)
            raise
        finally:
            _current.reset(token)

    @contextlib.contextmanager
    def watch(self, channel: socket.socket) -> Iterator[None]:
        with self._lock:
            self.check()
            self._channels.add(channel)
        try:
            yield
        finally:
            with self._lock:
                self._channels.remove(channel)


def current_batch() -> ReviewBatch | None:
    return _current.get()
