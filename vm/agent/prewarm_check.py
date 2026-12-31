"""Compare cold and idle single-use Linux probe boots. No arbitrary jobs or routes."""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import socket
import subprocess
import sys
from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.config.agent_vm import AgentVM
from core.config.agent_vm_trust import ImageSeal, _identity
from core.sandbox.agent_vm import capacity, credentials, runner
from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm.cancellation import ReviewBatch
from core.security.mac_key import _guard_key_launch
from vm.agent import benchmark
from vm.agent.benchmark import _require, _stats

clock = benchmark.clock
HOLD = 3.0
MAX_IDLE = 5.0
DISCARDS = ("cancelled", "policy", "expired", "image")
BOOT_ID = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\n")


def _sample(process: subprocess.Popen) -> tuple[int, float, float]:
    """Read only the supervisor's sole live child. No command lines or system totals."""
    _require(process.poll() is None)
    child, = subprocess.check_output(
        ["/usr/bin/ps", "--ppid", str(process.pid), "-o", "pid="],
        stderr=subprocess.DEVNULL, timeout=1,
    ).split()
    pid = int(child)
    _require(os.getpgid(pid) == process.pid)
    fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
    _require(int(fields[1]) == process.pid and fields[0] != b"Z" and process.poll() is None)
    cpu = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    rss = int(fields[21]) * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
    _require(cpu >= 0 and rss > 0)
    return pid, cpu, rss


def _discard(
    machine: AgentVM, batch: ReviewBatch, stream: socket.socket, expires: float,
) -> str | None:
    try:
        batch.check()
    except CancelledError:
        return "cancelled"
    if not credentials.required() or capacity.limit() != 1:
        return "policy"
    try:
        machine.check_seal()
    except (ValueError, OSError):
        return "image"
    if clock() >= expires:
        return "expired"
    # No guest traffic is expected between the greeting and assignment.
    _require(not select.select([stream], [], [], 0)[0])
    return None


def _result(stream: socket.socket, deadline: float, seen: set[bytes]) -> None:
    # Exactly one 37-byte write by the inert guest, followed by a clean
    # exit. Reject all other frames, including any request to open a route.
    runner._expect(stream, deadline, wire.HEADER.pack(b"1", 0, 37))
    identity = b""
    while len(identity) < 37:
        stream.settimeout(wire.remaining(deadline))
        part = stream.recv(37 - len(identity))
        _require(bool(part))
        identity += part
    _require(BOOT_ID.fullmatch(identity) is not None and identity not in seen)
    seen.add(identity)


def _assigned(
    stream: socket.socket, expires: float, seen: set[bytes], stamps: dict[str, float],
) -> None:
    _require("assigned" not in stamps)
    stamps["assigned"] = clock()
    # Construct only this fixed fixture and only at assignment. No caller
    # command, grants, provider, host files, proxy, or input parameter.
    job = json.dumps({
        "args": [], "env": {}, "roots": [], "file_target": None, "output": None,
        "system_prompt": None, "prompt": '{"workload":"single-use"}', "timeout": 15,
    }).encode()
    stream.settimeout(wire.remaining(expires))
    stream.sendall(wire.frame(b"J", job) + wire.frame(b"F"))
    deadline = clock() + 15
    runner._expect(stream, deadline, wire.frame(b"A"))
    stream.settimeout(wire.remaining(deadline))
    stream.sendall(wire.frame(b"G"))
    _result(stream, deadline, seen)
    stamps["result"] = clock()
    runner._expect(stream, deadline, wire.frame(b"R", b"\0" * 4))
    stamps["terminal"] = clock()


def _exercise(
    machine: AgentVM, process: subprocess.Popen, batch: ReviewBatch, stream: socket.socket,
    case: str, generation: Path, seen: set[bytes], stamps: dict[str, float],
) -> dict[str, float]:
    deadline = stamps["start"] + runner._BOOT_TIMEOUT_S
    runner._expect(stream, deadline, wire.frame(b"V", wire.PROBE_VERSION))
    stamps["hello"] = clock()
    expires = min(deadline, stamps["hello"] + MAX_IDLE)
    _require(_discard(machine, batch, stream, expires) is None)
    metrics: dict[str, float] = {}
    request = stamps["queued"]
    if case == "cancelled":
        batch.cancel(CancelledError())
    elif case == "policy":
        os.environ[credentials.POLICY] = "allow-standalone"
    elif case == "image":
        # Change only a private canary included in the actual file seal.
        with generation.open("ab") as output:
            output.write(b"rotated")
    elif case == "idle":
        before = _sample(process)
        measured = clock()
        until = measured + HOLD
    elif case == "expired":
        until = expires
    else:
        _require(case == "cold")

    if case in ("idle", "expired"):
        while (left := until - clock()) > 0:
            if _discard(machine, batch, stream, expires):
                break
            select.select([stream], [], [], min(0.1, left))
    if case == "idle":
        after = _sample(process)
        _require(before[0] == after[0] and after[1] >= before[1])
        request = clock()
        metrics.update(
            idle_cpu_ms=1000 * (after[1] - before[1]),
            sample_ms=1000 * (request - measured),
            idle_rss_mib=after[2],
        )
    reason = _discard(machine, batch, stream, expires)
    if case in DISCARDS:
        _require(reason == case and "assigned" not in stamps)
        return {}
    _require(reason is None)
    _assigned(stream, expires, seen, stamps)
    result = stamps["result"]
    metrics.update(
        preassignment_ms=1000 * (stamps["assigned"] - stamps["hello"]),
        request_to_assignment_ms=1000 * (stamps["assigned"] - request),
        request_to_result_ms=1000 * (result - request),
        start_to_result_ms=1000 * (result - stamps["start"]),
    )
    return metrics


def _trial(machine: AgentVM, case: str, generation: Path, seen: set[bytes]) -> dict[str, float]:
    stamps = {"queued": clock()}
    batch = ReviewBatch()

    @_guard_key_launch
    def launch() -> dict[str, float]:
        with (
            benchmark._single_launch(machine, stamps) as launched,
            runner._boot(machine) as stream,
            batch.watch(stream),
        ):
            process, = launched
            return _exercise(machine, process, batch, stream, case, generation, seen, stamps)

    with (
        patch.dict(os.environ, {capacity.MAX_GUESTS: "1", credentials.POLICY: "dispatcher-only"}),
        capacity.reserve(stamps["queued"] + 60, batch.check) as slot,
    ):
        _require(slot.slots == 1 and len(capacity.supervisor_fds()) == 1)
        admitted = clock()
        row = launch()
        stopped = clock()
    if row:
        row.update(
            queue_ms=1000 * slot.queue_seconds,
            boot_ms=1000 * (stamps["hello"] - stamps["start"]),
            slot_ms=1000 * (stopped - admitted),
            teardown_ms=1000 * (stopped - stamps["terminal"]),
        )
    return row


def _measure(machine: AgentVM, work: Path, repetitions: int) -> dict:
    image = work / "probe"
    _require((image / "probe-only").is_file() and machine.kernel.parent == image
             and machine.initrd.parent == image)
    generation = work / "test-generation"
    with generation.open("xb") as output:
        output.write(b"initial")
    files = (machine.kernel, machine.initrd, machine.qemu, image / "agent-vm.json", generation)
    seal = ImageSeal(tuple((path, _identity(path.lstat())) for path in files))
    machine = replace(machine, seal=seal)
    seen: set[bytes] = set()
    rows: dict[str, list[dict[str, float]]] = {"cold": [], "idle": []}
    for pair in range(repetitions):
        for case in (("cold", "idle") if pair % 2 == 0 else ("idle", "cold")):
            print(f"Pair {pair + 1} of {repetitions}, {case}", file=sys.stderr, flush=True)
            rows[case].append(_trial(machine, case, generation, seen))
    for case in DISCARDS:
        print(f"Discard test, {case}", file=sys.stderr, flush=True)
        _require(_trial(machine, case, generation, seen) == {})
    _require(len(seen) == 2 * repetitions)
    return {
        "experiment": "single-use", "enabled": False, "max_idle_s": MAX_IDLE,
        "slots": 1, "vcpus": capacity.VCPUS, "guest_mib": capacity.GUEST_MIB,
        "assigned": len(seen), "distinct_boots_with_fresh_scratch": len(seen),
        "confirmed_boots": len(seen) + len(DISCARDS), "surviving_guest_groups": 0,
        "unused_discarded": list(DISCARDS),
        "metrics": {case: {key: _stats([item[key] for item in trials]) for key in trials[0]}
                    for case, trials in rows.items()},
    }


def run(commit: str, repetitions: int, emulated: bool, qemu: Path | None) -> dict:
    if sys.platform != "linux" or not Path("/usr/bin/ps").is_file():
        return {"status": "unavailable", "phase": "prerequisites"}
    return benchmark._run_probe(commit, repetitions, emulated, qemu, _measure)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trusted-commit", required=True)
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
