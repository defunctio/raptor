"""Exercise the measurement peer and saved summaries without a hypervisor."""

import json
import os
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import pytest

from core.sandbox.agent_vm import capacity
from core.sandbox.agent_vm import protocol as wire
from core.testing.module_bindings import patch_module_attribute
from vm.agent import benchmark


@pytest.mark.parametrize("streams", [1, 8, wire.MAX_CONNECTIONS])
def test_simultaneous_echo_preserves_channel_identity(short_sock_dir, streams):
    path = str(short_sock_dir / "echo.sock")
    with socket.socket(socket.AF_UNIX) as server, ThreadPoolExecutor(max_workers=1) as pool, ExitStack() as stack:
        server.bind(path)
        server.listen(streams)
        stop = threading.Event()
        stack.callback(stop.set)
        task = pool.submit(benchmark._serve, server, streams, stop)
        clients = {}
        for index in reversed(range(streams)):
            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
            sock.settimeout(10)
            sock.connect(path)
            sock.sendall(bytes([index]))
            clients[index] = (sock, stack.enter_context(sock.makefile("rb")))
        for step in range(benchmark.ROUNDS):
            for index, (sock, reader) in clients.items():
                data = reader.read(benchmark.PACKET)
                assert data == bytes([index, step]) * (benchmark.PACKET // 2)
                sock.sendall(data[:31])
                sock.sendall(data[31:])
        samples = task.result(timeout=10)
        assert len(samples) == streams * benchmark.ROUNDS
        assert all(start < end for start, end in samples)


@pytest.mark.parametrize("problem", ["wrong", "truncated", "duplicate", "unknown"])
def test_invalid_traffic_cannot_produce_throughput(short_sock_dir, problem):
    path = str(short_sock_dir / "echo.sock")
    with socket.socket(socket.AF_UNIX) as server, ThreadPoolExecutor(max_workers=1) as pool, ExitStack() as stack:
        server.bind(path)
        server.listen()
        stop = threading.Event()
        stack.callback(stop.set)
        count = 2 if problem == "duplicate" else 1
        task = pool.submit(benchmark._serve, server, count, stop)
        for _ in range(count):
            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
            sock.settimeout(10)
            sock.connect(path)
            sock.sendall(bytes([8 if problem == "unknown" else 0]))
        if problem in ("wrong", "truncated"):
            with sock.makefile("rb") as reader:
                assert reader.read(benchmark.PACKET) == bytes(benchmark.PACKET)
            sock.sendall(b"x" * (benchmark.PACKET if problem == "wrong" else 1))
            sock.shutdown(socket.SHUT_WR)
        with pytest.raises(ValueError):
            task.result(timeout=10)


def test_nearest_rank_tail_and_median():
    assert benchmark._stats(list(range(20, 0, -1))) == {"median": 10.5, "p95": 19}
    assert benchmark._stats([2.0]) == {"median": 2.0, "p95": 2.0}
    for invalid in ([], [-1], [float("inf")], [float("nan")]):
        with pytest.raises(ValueError):
            benchmark._stats(invalid)


def test_generated_profiles_count_all_rounds_and_repetitions(tmp_path, monkeypatch):
    def trial(machine, work, layout, streams):
        assert work.is_dir()
        return {"cold_boot_ms": 50.0}, [0.5] * streams * benchmark.ROUNDS

    monkeypatch.setattr(benchmark, "_trial", trial)
    data = benchmark._measure(None, tmp_path, 3)
    assert data["confirmed_boots"] == 18 and data["surviving_guest_groups"] == 0
    assert data["bytes_per_pipe"] == 512 * 1024
    assert {c["streams"] for c in data["profiles"]} == {1, 8, wire.MAX_CONNECTIONS}
    assert {c["layout"] for c in data["profiles"]} == {"small", "large"}
    for case in data["profiles"]:
        assert case["round_trips"] == case["streams"] * 3 * benchmark.ROUNDS
        assert case["round_trip_ms"]["p95"] == 0.5
    assert str(tmp_path) not in json.dumps(data, allow_nan=False)


@pytest.mark.parametrize("problem", [
    "untrusted", "count", "override", "native", "build", "mismatch", "run", "relay_timeout",
    "invalid_cap", "valid_cap", "no_cap",
])
def test_probe_admission_and_evidence(monkeypatch, problem):
    revision = "a" * 40
    monkeypatch.setattr(capacity, "_resources", lambda: (9, 16384))
    monkeypatch.delenv(capacity.MAX_GUESTS, raising=False)
    if problem in ("invalid_cap", "valid_cap"):
        monkeypatch.setenv(capacity.MAX_GUESTS, "" if problem == "invalid_cap" else "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ignored")
    monkeypatch.setattr(benchmark.acceptance, "_trusted", lambda commit: problem != "untrusted")
    monkeypatch.setattr(benchmark.AgentVM, "host_platform", lambda: ("x86_64", "q35", "kvm"))
    monkeypatch.setattr(benchmark.acceptance, "_hypervisor",
                        lambda *a: None if problem == "native" else Path("tool"))
    patch_module_attribute(monkeypatch, benchmark, "shutil", "which", lambda *a: "docker")

    def build(cmd, **kwargs):
        assert problem != "invalid_cap"
        if problem == "build":
            raise OSError("private")
        image = Path(cmd[-1])
        image.mkdir()
        (image / "probe-only").touch()
        (image / "agent-vm.json").write_text(json.dumps({
            "schema": 1, "architecture": "x86_64", "protocol": wire.PROBE_VERSION.decode(),
            "revision": "b" * 40 if problem == "mismatch" else revision,
        }))

    def measure(*args):
        if problem in ("valid_cap", "no_cap"):
            assert "ANTHROPIC_API_KEY" not in os.environ
            assert capacity.limit() == (1 if problem == "valid_cap" else 4)
            return {}
        if problem == "relay_timeout":
            raise benchmark._TrialFailure("relay_timeout") from TimeoutError("private")
        assert problem == "run"
        raise ValueError("private")

    patch_module_attribute(monkeypatch, benchmark, "subprocess", "run", build)
    monkeypatch.setattr(benchmark, "_measure", measure)
    data = benchmark.run(revision, 0 if problem == "count" else 1, False,
                         Path("private") if problem == "override" else None)
    if problem in ("valid_cap", "no_cap"):
        assert data["status"] == "passed"
        return
    if problem in ("untrusted", "count", "override", "invalid_cap"):
        assert data["status"] == "refused"
    elif problem == "native":
        assert data["status"] == "unavailable"
    else:
        assert data["status"] == "failed"
        assert data["phase"] == {"run": "measurement", "relay_timeout": "relay_timeout"}.get(problem, "build")
    assert "private" not in json.dumps(data) and "profiles" not in data and "accelerator" not in data
