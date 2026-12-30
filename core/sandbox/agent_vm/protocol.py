"""One job per virtio port. Shared by the launcher and the guest init.

Setup is strictly turn-based. Once the host commits the job, the port
multiplexes captured output and connections to ONE host-selected socket.
There is no protocol for requesting a host path, address or command.
"""

from __future__ import annotations

import contextlib
import os
import selectors
import socket
import struct
import time
from collections.abc import Callable

VERSION = b"raptor-agent-vm/4"
PROBE_VERSION = VERSION + b"/probe"
AGENT = "/usr/local/bin/claude"
RAPTOR = "/opt/raptor"
PROMPT = "/run/agent-system"
PORT = 61781
CHUNK = 64 * 1024
MAX_JOB = 8 * 1024 * 1024
MAX_FILE = 32 * 1024 * 1024
MAX_STREAM = 16 * 1024 * 1024
REPORT_SUFFIXES = (".json", ".md", ".txt", ".jsonl", ".csv")
RUN_RECORD = ".raptor-run.json"
RESERVED = frozenset({
    ".audit", ".sandbox-denials.jsonl", ".sandbox-observe.jsonl",
    "proxy-events.jsonl", "proxy-events.count.json", "cc-proxy-spend.json",
    "credential-posture.json", "sandbox-summary.json", "sandbox-events.jsonl",
    "sandbox-audit-degraded.json", "egress-summary.json", "sandbox-activity.txt",
    "sandbox-activity.jsonl", "sandbox-activity-summary.json", "sandbox-triage.json",
    "sandbox-triage-deep.json", "events.jsonl", "dispatch-child-tail.log", "agent-vm.jsonl",
})
# A skill may consume these handoffs when staged by the parent. It cannot
# manufacture one on the host if the operator did not supply it.
# Inventory frames minted with a guest key have no authority on the
# host. Neither a project nor a standalone run accepts guest copies.
INVENTORY_FILES = frozenset({"checklist.json", "checklist"})
HOST_FILES = RESERVED | INVENTORY_FILES | {
    "pipeline-config-overrides.json", "parent-checklist-pointer.json",
    "selected-findings.json", "validate-postpass.json",
}
MAX_CONNECTIONS = 32
MAX_PENDING = 4 * 1024 * 1024
# tag, connection number (zero outside the relay), payload length
HEADER = struct.Struct("!cII")
# Snapshot file headers carry the source's modification time in Unix
# nanoseconds. Copying a file must not refresh a time-limited handoff.
MTIME = struct.Struct("!q")


class ProtocolError(Exception):
    """An invalid, truncated or over-budget exchange."""


def frame(tag: bytes, data: bytes = b"", channel: int = 0) -> bytes:
    return HEADER.pack(tag, channel, len(data)) + data


def remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


class _Link:
    """Bounded, non-blocking writes keep a slow peer off the other streams."""

    def __init__(self, fd: int, poll: selectors.BaseSelector) -> None:
        self.fd = fd
        self.poll = poll
        self.pending = bytearray()
        self.closing = False
        os.set_blocking(fd, False)
        poll.register(fd, selectors.EVENT_READ, self)

    def send(self, data: bytes) -> None:
        if len(self.pending) + len(data) > MAX_PENDING:
            raise ProtocolError("VM relay backlog limit exceeded")
        if not self.pending:
            self.poll.modify(self.fd, selectors.EVENT_READ | selectors.EVENT_WRITE, self)
        self.pending.extend(data)

    def flush(self) -> None:
        if self.pending:
            try:
                del self.pending[:os.write(self.fd, self.pending)]
            except BlockingIOError:
                return
        if not self.pending:
            self.poll.modify(self.fd, selectors.EVENT_READ, self)


def relay(
    fd: int, *, deadline: float, peer: str | socket.socket,
    receive: Callable[[bytes, bytes], bool] | None = None,
    streams: dict[int, bytes] | None = None,
) -> None:
    """Relay to a private Unix socket (host) or accept loopback clients (guest).

    The guest also sends the child's two pipes. It stops once both reach EOF
    and the port drains. The host stops on the terminal result frame. Never
    use a destination or a descriptor supplied by the other side.
    """
    guest = isinstance(peer, socket.socket)
    pipes = dict(streams or {})
    connections: dict[int, _Link] = {}
    incoming = bytearray()
    sequence = 0
    with selectors.DefaultSelector() as poll, contextlib.ExitStack() as cleanup:
        port = _Link(fd, poll)
        cleanup.callback(os.set_blocking, fd, True)
        if isinstance(peer, socket.socket):
            poll.register(peer, selectors.EVENT_READ, peer)
            for pipe in pipes:
                poll.register(pipe, selectors.EVENT_READ)

        def close(number: int, *, notify: bool) -> None:
            link = connections.pop(number)
            poll.unregister(link.fd)
            os.close(link.fd)
            if notify:
                port.send(frame(b"C", channel=number))

        def add(number: int, sock: socket.socket) -> None:
            with sock:
                connections[number] = _Link(sock.fileno(), poll)
                sock.detach()

        def process(tag: bytes, number: int, data: bytes) -> bool:
            nonlocal sequence
            if number == 0:
                if receive is None:
                    raise ProtocolError("unexpected host control message")
                return receive(tag, data)
            if tag == b"O":
                if isinstance(peer, socket.socket) or data or number <= sequence or len(connections) >= MAX_CONNECTIONS:
                    raise ProtocolError("invalid VM connection request")
                sequence = number
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(min(remaining(deadline), 2.0))
                    sock.connect(peer)
                    add(number, sock)
            elif tag == b"C" and not data:
                if number in connections:
                    link = connections[number]
                    if link.pending:
                        link.closing = True
                    else:
                        close(number, notify=False)
            elif tag == b"D" and 0 < len(data) <= CHUNK:
                # In-flight data may race the other end's close. Channel
                # numbers are never reused, so it cannot reach a new peer.
                if number in connections:
                    connections[number].send(data)
            else:
                raise ProtocolError("invalid VM relay message")
            return False

        paused = False
        try:
            while not guest or pipes or port.pending:
                # Backpressure on stdout/stderr must not kill an otherwise
                # valid large response or block provider traffic.
                if pipes and not paused and len(port.pending) >= MAX_PENDING // 2:
                    for pipe in pipes:
                        poll.unregister(pipe)
                    paused = True
                elif paused and len(port.pending) <= MAX_PENDING // 4:
                    for pipe in pipes:
                        poll.register(pipe, selectors.EVENT_READ)
                    paused = False
                for key, events in poll.select(remaining(deadline)):
                    if key.data is port:
                        if events & selectors.EVENT_WRITE:
                            port.flush()
                        if not events & selectors.EVENT_READ:
                            continue
                        try:
                            block = os.read(fd, CHUNK)
                        except BlockingIOError:
                            continue
                        if not block:
                            raise ProtocolError("lost VM connection")
                        incoming.extend(block)
                        while len(incoming) >= HEADER.size:
                            tag, number, size = HEADER.unpack_from(incoming)
                            if size > CHUNK:
                                raise ProtocolError("oversized VM frame")
                            end = HEADER.size + size
                            if len(incoming) < end:
                                break
                            data = bytes(incoming[HEADER.size:end])
                            del incoming[:end]
                            if process(tag, number, data):
                                return
                    elif key.data is peer:
                        client, _ = peer.accept()
                        with client:
                            if len(connections) < MAX_CONNECTIONS:
                                sequence += 1
                                add(sequence, client)
                                port.send(frame(b"O", channel=sequence))
                    elif key.fd in pipes:
                        block = os.read(key.fd, CHUNK)
                        if block:
                            port.send(frame(pipes[key.fd], block))
                        else:
                            poll.unregister(key.fd)
                            del pipes[key.fd]
                    else:
                        link = key.data
                        # A port event in the same batch may have retired it.
                        number = next((n for n, c in connections.items() if c is link), None)
                        if number is None:
                            continue
                        try:
                            if events & selectors.EVENT_WRITE:
                                link.flush()
                            if link.closing:
                                if not link.pending:
                                    close(number, notify=False)
                                continue
                            if events & selectors.EVENT_READ:
                                block = os.read(link.fd, CHUNK)
                                if block:
                                    port.send(frame(b"D", block, number))
                                else:
                                    close(number, notify=True)
                        except BlockingIOError:
                            continue
                        except OSError:
                            close(number, notify=True)
        finally:
            for link in connections.values():
                os.close(link.fd)
