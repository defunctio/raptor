"""Measure disposable probe guests with generated inputs and a local echo peer."""

from __future__ import annotations

import argparse
import json
import math
import os
import resource
import selectors
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.config.agent_vm import AgentVM, check_local_qemu
from core.sandbox.agent_vm import capacity
from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm import runner
from core.sandbox.errors import SandboxSetupError
from vm.agent import acceptance

MIB = 1024 * 1024
LAYOUTS = {"small": (1024, 1024), "large": (1, 16 * MIB)}
COUNTS = (1, 8, wire.MAX_CONNECTIONS)
ROUNDS = 16
PACKET = 4096
PIPE = 32 * 1024
REPORT = 4 * MIB
clock = time.perf_counter


class _TrialFailure(Exception):
    """Only fixed phase labels may reach the command's public summary."""

    def __init__(self, phase: str):
        self.phase = phase


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("incomplete or inconsistent VM benchmark")


def _stats(samples: list[float]) -> dict[str, float]:
    _require(bool(samples) and all(math.isfinite(x) and x >= 0 for x in samples))
    ordered = sorted(samples)
    return {
        "median": round(statistics.median(ordered), 4),
        "p95": round(ordered[math.ceil(len(ordered) * 0.95) - 1], 4),
    }


def _serve(server: socket.socket, streams: int, stopped: threading.Event) -> list[tuple[float, float]]:
    """Measure each complete round trip on the host's monotonic clock."""
    clients: dict[int, socket.socket] = {}
    samples = []
    with ExitStack() as stack, selectors.DefaultSelector() as poll:
        server.settimeout(0.25)
        while len(clients) < streams:
            _require(not stopped.is_set())
            try:
                client, _ = server.accept()
            except TimeoutError:
                continue
            stack.enter_context(client)
            client.settimeout(30)
            header = client.recv(1)
            _require(len(header) == 1 and header[0] < streams and header[0] not in clients)
            clients[header[0]] = client
        # One host peer keeps every channel in flight without introducing a
        # barrier and a scheduling dependency on 32 separate host threads.
        for step in range(ROUNDS):
            pending = {}
            for index, client in clients.items():
                packet = bytes([index, step]) * (PACKET // 2)
                pending[client] = (clock(), packet)
                client.sendall(packet)
                poll.register(client, selectors.EVENT_READ, client)
            deadline = clock() + 30
            while pending:
                ready = poll.select(max(0.0, deadline - clock()))
                if not ready:
                    raise TimeoutError
                for key, _ in ready:
                    client = key.data
                    start, expected = pending[client]
                    block = client.recv(len(expected))
                    _require(bool(block) and expected.startswith(block))
                    if len(block) == len(expected):
                        samples.append((start, clock()))
                        poll.unregister(client)
                        del pending[client]
                    else:
                        pending[client] = (start, expected[len(block):])
    return samples


@contextmanager
def _single_launch(machine: AgentVM, stamps: dict[str, float]):
    """Require one supervised launch, a clean exit and an empty process group."""
    launched: list[subprocess.Popen] = []

    def spawn(command, **kwargs):
        _require(command.count("-accel") == 1 and command[command.index("-accel") + 1] == machine.accelerator)
        _require(kwargs["start_new_session"] and not launched)
        stamps["start"] = clock()
        proc = subprocess.Popen(command, **kwargs)
        launched.append(proc)
        return proc

    processes = SimpleNamespace(**vars(subprocess))
    processes.Popen = spawn
    with patch.object(runner, "subprocess", processes):
        yield launched
    _require(len(launched) == 1 and launched[0].returncode == 0)
    try:
        os.killpg(launched[0].pid, 0)
    except ProcessLookupError:
        return
    raise ValueError("guest group still active")


@contextmanager
def _observe(machine: AgentVM, stamps: dict[str, float]):
    """Instrument only this isolated process. Keep production launch and relay intact."""
    boot, expect = runner._boot, runner._expect

    @contextmanager
    def observed_boot(vm):
        with boot(vm) as channel:
            yield channel
        stamps["reaped"] = clock()

    def handshake(sock, deadline, data):
        expect(sock, deadline, data)
        phase = {wire.frame(b"V", wire.PROBE_VERSION): "hello", wire.frame(b"A"): "ready"}[data]
        stamps[phase] = clock()

    class ObservedResult(runner.Result):
        def receive(self, tag: bytes, data: bytes) -> bool:
            if tag == b"F":
                _require("report" not in stamps)
                stamps["report"] = clock()
            done = super().receive(tag, data)
            if done:
                stamps["terminal"] = clock()
            return done

    with (
        _single_launch(machine, stamps),
        patch.object(runner, "_runtime", return_value=machine),
        patch.object(runner, "_boot", observed_boot),
        patch.object(runner, "_expect", handshake),
        patch.object(runner, "Result", ObservedResult),
        patch.object(wire, "VERSION", wire.PROBE_VERSION),
        patch.object(runner, "_BOOT_TIMEOUT_S", 180 if machine.accelerator == "tcg" else runner._BOOT_TIMEOUT_S),
    ):
        yield


def _cpu() -> tuple[float, float]:
    child = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.process_time(), child.ru_utime + child.ru_stime


def _trial(machine: AgentVM, root: Path, layout: str, streams: int) -> tuple[dict, list[float]]:
    source, output = root / "source", root / "output"
    source.mkdir()
    output.mkdir()
    count, size = LAYOUTS[layout]
    for index in range(count):
        (source / f"{index}.txt").write_bytes(index.to_bytes(4, "big") * (size // 4))
    request = {
        "workload": "transport", "target": str(source), "files": count, "bytes": size,
        "streams": streams, "rounds": ROUNDS, "packet": PACKET, "pipe": PIPE, "report": REPORT,
    }
    stamps: dict[str, float] = {}
    stopped = threading.Event()
    with socket.socket(socket.AF_UNIX) as server, ThreadPoolExecutor(max_workers=1) as pool:
        path = root / "llm-child.sock"
        server.bind(str(path))
        server.listen(streams)
        peer = pool.submit(_serve, server, streams, stopped)
        try:
            with _observe(machine, stamps):
                cpu, child = _cpu()
                started = clock()
                result = runner.run_agent_vm(
                    [wire.AGENT], target=source, prompt=json.dumps(request), timeout=300, env={},
                    output=output, proxy_hosts=[], caller_label="vm-measure", dispatcher=path,
                )
                end = clock()
                cpu_end, child_end = _cpu()
        except (Exception, SandboxSetupError) as error:
            stage = next((s for s in ("reaped", "terminal", "report", "ready", "hello", "start")
                          if s in stamps), "launch")
            raise _TrialFailure("after_" + stage) from error
        finally:
            stopped.set()
        try:
            samples = peer.result()
        except TimeoutError as error:
            raise _TrialFailure("relay_timeout") from error
        except (OSError, ValueError) as error:
            raise _TrialFailure("relay_integrity") from error
    if result.returncode != 0:
        raise _TrialFailure("guest_exit")
    if (len(samples) != ROUNDS * streams or result.stdout != "O" * (PIPE * ROUNDS)
            or result.stderr != "E" * (PIPE * ROUNDS)):
        raise _TrialFailure("stream_integrity")
    if (output / "transfer.txt").read_bytes() != b"0123456789abcdef" * (REPORT // 16):
        raise _TrialFailure("report_integrity")
    start, hello, ready, report, terminal, reaped = (
        stamps[k] for k in ("start", "hello", "ready", "report", "terminal", "reaped")
    )
    _require(started <= start < hello < ready < report < terminal <= reaped <= end)
    traffic = max(b for _, b in samples) - min(a for a, _ in samples)
    _require(traffic > 0)
    return {
        "cold_boot_ms": 1000 * (hello - start),
        "time_to_ready_ms": 1000 * (ready - started),
        "stage_ms": 1000 * (ready - hello),
        "stage_mib_s": count * size / MIB / (ready - hello),
        "relay_ms": 1000 * traffic,
        "relay_mib_s": 2 * PACKET * streams * ROUNDS / MIB / traffic,
        "report_ms": 1000 * (terminal - report),
        "report_mib_s": REPORT / MIB / (terminal - report),
        "teardown_ms": 1000 * (reaped - terminal),
        "total_ms": 1000 * (end - started),
        "host_cpu_s": cpu_end - cpu, "child_cpu_s": child_end - child,
    }, [1000 * (b - a) for a, b in samples]


def _measure(machine: AgentVM, work: Path, repetitions: int) -> dict:
    profiles = []
    divisor = MIB if sys.platform == "darwin" else 1024
    before = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / divisor
    for layout, (count, size) in LAYOUTS.items():
        for streams in COUNTS:
            rows, latency = [], []
            for repeat in range(repetitions):
                print(f"{layout} {streams} streams {repeat + 1}/{repetitions}", file=sys.stderr, flush=True)
                with tempfile.TemporaryDirectory(dir=work) as directory:
                    row, samples = _trial(machine, Path(directory), layout, streams)
                rows.append(row)
                latency.extend(samples)
            _require(len(latency) == repetitions * ROUNDS * streams)
            profiles.append({
                "layout": layout, "files": count, "input_bytes": count * size, "streams": streams,
                "round_trips": len(latency), "round_trip_ms": _stats(latency),
                "metrics": {name: _stats([row[name] for row in rows]) for name in rows[0]},
            })
    return {
        "profiles": profiles, "rounds_per_boot": ROUNDS, "message_bytes": PACKET,
        "bytes_per_pipe": PIPE * ROUNDS, "report_bytes": REPORT,
        "confirmed_boots": repetitions * len(profiles), "surviving_guest_groups": 0,
        "host_peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / divisor, 2),
        "child_peak_rss_mib": round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / divisor, 2),
        "child_peak_before_trials_mib": round(before, 2),
    }


def _run_probe(
    commit: str, repetitions: int, emulated: bool, qemu: Path | None,
    measure: Callable[[AgentVM, Path, int], dict],
) -> dict:
    summary: dict = {"schema": 1, "mode": "emulated" if emulated else "native"}
    phase = "admission"
    try:
        if (not 1 <= repetitions <= 30 or (qemu and not emulated) or not acceptance._trusted(commit)):
            return dict(summary, status="refused")
        check_local_qemu()
        capacity.operator_env()
        arch, model, native = AgentVM.host_platform()
        requested = "tcg" if emulated else native
        summary.update(host=sys.platform, architecture=arch, requested_accelerator=requested,
                       revision=commit, repetitions=repetitions)
        phase = "prerequisites"
        tool = acceptance._hypervisor(arch, requested, qemu)
        if not tool or not shutil.which("docker"):
            return dict(summary, status="unavailable")
        phase = "build"
        with tempfile.TemporaryDirectory(prefix="vm-b-") as directory:
            work = Path(directory).resolve()
            image, home = work / "probe", work / "home"
            home.mkdir(mode=0o700)
            subprocess.run(
                [str(acceptance.ROOT / "vm/agent/build"), "--probe", str(image)],
                cwd=acceptance.ROOT, check=True, timeout=1800,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            declaration = json.loads((image / "agent-vm.json").read_bytes())
            _require((image / "probe-only").is_file() and declaration == {
                "architecture": arch, "schema": 1, "revision": commit,
                "protocol": wire.PROBE_VERSION.decode("ascii"),
            })
            _require(acceptance._trusted(commit))
            machine = AgentVM(tool, image / "vmlinuz", image / "initramfs.cpio.gz", model, requested)
            phase = "measurement"
            check_local_qemu()
            with patch.dict(os.environ, {
                **capacity.operator_env(),
                "HOME": str(home), "TMPDIR": str(work), "PATH": os.defpath,
                "XDG_DATA_HOME": str(home / "data"), "RAPTOR_DIR": str(acceptance.ROOT),
            }, clear=True):
                metrics = measure(machine, work, repetitions)
            _require(acceptance._trusted(commit))
            return dict(summary, status="passed", accelerator=requested, protocol=declaration["protocol"],
                        integrity="verified", **metrics)
    except _TrialFailure as failure:
        return dict(summary, status="failed", phase=failure.phase)
    except (Exception, SandboxSetupError):
        # Keep local paths, child output and environment out of saved data.
        status = {"admission": "refused", "prerequisites": "unavailable"}.get(phase, "failed")
        return dict(summary, status=status, phase=phase)


def run(commit: str, repetitions: int, emulated: bool, qemu: Path | None) -> dict:
    return _run_probe(commit, repetitions, emulated, qemu, _measure)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trusted-commit", required=True, help="independently reviewed full Git SHA")
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--emulated", action="store_true")
    parser.add_argument("--tcg-qemu", type=Path)
    options = parser.parse_args()
    try:
        result = run(options.trusted_commit, options.repetitions, options.emulated, options.tcg_qemu)
    except KeyboardInterrupt:
        result = {"status": "failed", "phase": "interrupted"}
    print(json.dumps(result, allow_nan=False, sort_keys=True))
    return {"passed": 0, "unavailable": 2, "refused": 3, "failed": 1}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
