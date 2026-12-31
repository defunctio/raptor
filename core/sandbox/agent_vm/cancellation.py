"""Stop only the active VM channels belonging to one review batch."""

from __future__ import annotations

import contextlib
import socket
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextvars import ContextVar

from core.llm.budget_errors import is_budget_exceeded_error

_current: ContextVar[ReviewBatch | None] = ContextVar("review_batch", default=None)


class ReviewBatchCancelled(CancelledError):
    """The batch refused admission at a check before the execution grant."""


class ReviewBatch:
    """Bind a batch to its worker threads without changing dispatch callbacks."""

    def __init__(self, *, on_budget_stop: Callable[[BaseException], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._on_budget_stop = on_budget_stop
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
            raise ReviewBatchCancelled

    def run(self, work: Callable):
        token = _current.set(self)
        try:
            self.check()
            return work()
        except BaseException as exc:
            # Stop before this pool thread can take another queued review.
            # Ordinary item errors still follow the dispatcher's policy.
            if not isinstance(exc, Exception):
                self.cancel(exc)
            elif self.failure is None and is_budget_exceeded_error(exc):
                self.cancel(exc)
                if self._on_budget_stop is not None:
                    self._on_budget_stop(exc)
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
