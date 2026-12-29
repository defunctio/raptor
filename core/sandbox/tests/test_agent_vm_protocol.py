"""Exercise both relay endpoints locally. No VM, network or provider needed."""

import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

import pytest

from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm.transfer import Result


def _listener(path):
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen()
    listener.settimeout(10)
    return listener


def _read_exact(sock, length):
    received = bytearray()
    while len(received) < length:
        block = sock.recv(length - len(received))
        assert block
        received.extend(block)
    return received


def test_busy_stdout_and_stderr_do_not_starve_or_mix_provider_streams(short_sock_dir, monkeypatch):
    # Stop the host from reading until output has filled the guest queue.
    # A fail-on-full relay would lose a perfectly valid large response.
    paused = threading.Event()
    send = wire._Link.send

    def observe(self, data):
        send(self, data)
        if len(self.pending) >= wire.MAX_PENDING // 2:
            paused.set()

    monkeypatch.setattr(wire._Link, "send", observe)
    result = Result(allow_reports=False)
    deadline = time.monotonic() + 20
    provider = short_sock_dir / "provider"
    loopback = short_sock_dir / "guest"
    with ExitStack() as resources:
        def pair():
            return tuple(resources.enter_context(sock) for sock in socket.socketpair())

        host, guest = pair()
        out, stdout = pair()
        err, stderr = pair()
        server = resources.enter_context(_listener(provider))
        listener = resources.enter_context(_listener(loopback))
        guest.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, wire.CHUNK)
        stdout.settimeout(15)
        stderr.settimeout(15)
        payload = b"a" * (wire.MAX_PENDING + wire.CHUNK)
        pool = resources.enter_context(ThreadPoolExecutor(max_workers=4))
        # Release blocked writers on an assertion failure before joining.
        for sock in (out, err, host, guest):
            resources.callback(sock.shutdown, socket.SHUT_RDWR)
        vm = pool.submit(wire.relay, guest.fileno(), deadline=deadline, peer=listener,
                         streams={out.fileno(): b"1", err.fileno(): b"2"})
        first = pool.submit(stdout.sendall, payload)
        second = pool.submit(stderr.sendall, payload.upper())
        assert paused.wait(10)
        parent = pool.submit(wire.relay, host.fileno(), deadline=deadline,
                             peer=str(provider), receive=result.receive)
        channels = []
        for byte in (b"x", b"y"):
            client = resources.enter_context(socket.socket(socket.AF_UNIX))
            client.settimeout(10)
            client.connect(str(loopback))
            peer = resources.enter_context(server.accept()[0])
            peer.settimeout(10)
            request = byte * (wire.CHUNK + 19)
            client.sendall(request)
            assert _read_exact(peer, len(request)) == request
            channels.append((client, peer, request.upper()))
        for client, peer, response in reversed(channels):
            peer.sendall(response)
            peer.close()
            assert _read_exact(client, len(response)) == response
            assert not client.recv(1)
        first.result(timeout=10)
        second.result(timeout=10)
        stdout.shutdown(socket.SHUT_WR)
        stderr.shutdown(socket.SHUT_WR)
        vm.result(timeout=10)
        # Result headers and bodies can arrive in arbitrarily small pieces.
        for byte in wire.frame(b"R", bytes(4)):
            guest.sendall(bytes([byte]))
        parent.result(timeout=10)
        assert result.status == 0
        assert result.stdout == payload and result.stderr == payload.upper()


@pytest.mark.parametrize(("second", "maximum"), [(1, 2), (2, 1)])
def test_reused_or_excess_channels_close_the_relay(short_sock_dir, monkeypatch, second, maximum):
    monkeypatch.setattr(wire, "MAX_CONNECTIONS", maximum)
    path = short_sock_dir / "provider"
    host, guest = socket.socketpair()
    with host, guest, _listener(path) as server:
        guest.sendall(wire.frame(b"O", channel=1) + wire.frame(b"O", channel=second))
        with pytest.raises(wire.ProtocolError, match="connection request"):
            wire.relay(host.fileno(), deadline=time.monotonic() + 5, peer=str(path))
        with server.accept()[0] as peer:
            peer.settimeout(5)
            assert not peer.recv(1)
