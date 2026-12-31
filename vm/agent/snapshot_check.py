"""Evaluate full versus hypothetical incremental transfer on generated inputs only."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.config.agent_vm import AgentVM
from core.sandbox._protected_paths import require_config_outside_writable
from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm import runner, transfer
from core.sandbox.errors import SandboxSetupError
from core.security.mac_key import _guard_key_launch, existing_key_launch_exclusions
from core.source.streams import owned_fd
from vm.agent import benchmark
from vm.agent.benchmark import _require, _stats
from vm.agent.prewarm_check import BOOT_ID

STAMP = 1_600_000_000_123_456_789
LIMIT = 16 * 1024 * 1024
MAX_FILES = 1024
FIXTURE_NAME = re.compile(r"input/[0-9]{4}\.bin")
GUEST_CASES = ("initial", "unchanged", "edited", "deleted", "other_project")


@dataclass(frozen=True)
class _File:
    mtime: int
    data: bytes


@dataclass(frozen=True)
class _Project:
    root: Path
    # Independent authority for the exact synthetic blobs this test generated.
    allowed: frozenset[tuple[str, bytes]]
    epoch: object = field(default_factory=object)


@dataclass(frozen=True)
class _Grant:
    project: _Project
    target: Path
    extra: bool = False
    omit: frozenset[Path] = frozenset()

    @property
    def roots(self) -> tuple[Path, ...]:
        if self.extra:
            return self.target, self.target / "prior", self.project.root / "work"
        return (self.target,)


def _pin(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


def _digest(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _read(grant: _Grant, check: Callable[[], None]) -> dict[str, _File]:
    """Run a new admission and capture exactly the existing snapshot frames."""
    deadline = time.monotonic() + 30
    roots = grant.roots
    excluded = set(grant.omit)
    if grant.extra:
        excluded.add(roots[-1])
        excluded.update(path / "checklist.lock" for path in roots[1:])
    result: dict[str, _File] = {}
    pending: tuple[str, int] | None = None
    complete = False

    def capture(tag: bytes, data: bytes) -> None:
        nonlocal pending, complete
        check()
        _require(not complete)
        if tag == b"F":
            _require(pending is None)
            if not data:
                complete = True
                return
            mtime, = wire.MTIME.unpack_from(data)
            path = Path(os.fsdecode(data[wire.MTIME.size:]))
            name = path.relative_to(grant.project.root).as_posix()
            _require(".." not in path.parts and name not in result)
            pending = name, mtime
        else:
            if tag != b"B" or pending is None:
                raise ValueError("missing file header")
            result[pending[0]] = _File(pending[1], data)
            pending = None

    check()
    denied = transfer.protected_objects(roots)
    with ExitStack() as stack:
        opened = {}
        for root in roots:
            fd = stack.enter_context(owned_fd(transfer.open_root(root, allow_file=root == grant.target)))
            transfer.check_identity(os.fstat(fd), denied)
            opened[root] = fd
        if grant.extra:
            require_config_outside_writable([roots[-1]], descriptors=[opened[roots[-1]]])
        projects = transfer.prepare_checklists(opened, grant.target, denied, deadline)

        @_guard_key_launch
        def capture_snapshot() -> None:
            protected = denied | frozenset((d, i) for d, i, _ in existing_key_launch_exclusions())
            transfer.snapshot(opened, capture, exclude=excluded, deadline=deadline,
                              denied=protected, projects=projects)

        capture_snapshot()
        for path, fd in opened.items():
            _require(os.path.samestat(path.lstat(), os.fstat(fd)))
    _require(complete and pending is None)
    return result


@dataclass(frozen=True)
class _Previous:
    scope: tuple[object, ...]
    blobs: Mapping[str, tuple[bytes, bytes]]


class _Comparison:
    """One preceding synthetic view. Never passed to a runner or a guest."""

    def __init__(self) -> None:
        self.previous: _Previous | None = None

    def compare(
        self, grant: _Grant, check: Callable[[], None] = lambda: None,
    ) -> tuple[dict[str, _File], dict]:
        previous, self.previous = self.previous, None
        # An exception, cancellation or failed recheck leaves no retained view.
        pins = {path: _pin(path) for path in grant.roots}
        scope = (grant.project.epoch, pins[grant.target][:2], grant.extra)
        started = time.perf_counter()
        reference = _read(grant, check)
        middle = time.perf_counter()
        pins.update({grant.project.root / name: _pin(grant.project.root / name) for name in reference})
        fresh = _read(grant, check)
        _require(reference == fresh)
        eligible = previous.blobs if previous is not None and previous.scope == scope else {}
        keep: dict[str, tuple[bytes, bytes]] = {}
        visible: dict[str, _File] = {}
        hits = reused = full = retained = 0
        for name, item in fresh.items():
            check()
            data = item.data
            full += len(data)
            digest = _digest(data)
            if FIXTURE_NAME.fullmatch(name) and (name, digest) in grant.project.allowed:
                if name in eligible:
                    old_digest, old = eligible[name]
                    _require(_digest(old) == old_digest)
                    if digest == old_digest:
                        _require(len(old) == len(data) and old == data)
                        data = old
                        hits += 1
                        reused += len(data)
                retained += len(data)
                _require(retained <= LIMIT and len(keep) < MAX_FILES)
                keep[name] = digest, data
            # Never borrow a name or a timestamp from the preceding job.
            visible[name] = _File(item.mtime, data)
        _require(visible == reference)
        check()
        protected = transfer.protected_objects(grant.roots)
        for path, pin in pins.items():
            _require(_pin(path) == pin and pin[:2] not in protected)
        self.previous = _Previous(scope, MappingProxyType(keep))
        return visible, {
            "visible": len(visible), "hits": hits, "retained": len(keep),
            "body_bytes": full, "hypothetical_miss_bytes": full - reused,
            "bytes_to_restore": reused, "fresh_guest_bytes": full,
            "full_read_ms": (middle - started) * 1000,
            "comparison_ms": (time.perf_counter() - middle) * 1000,
        }


def _body(code: int, length: int) -> bytes:
    return code.to_bytes(4, "big") * (length // 4)


def _create(root: Path, count: int, size: int, *, alternate: bool = False) -> _Grant:
    _require(1 <= count <= MAX_FILES and size % 4 == 0 and 0 < count * size <= LIMIT)
    source = root / "input"
    source.mkdir(parents=True)
    allowed = set()
    for index in range(count):
        body = _body(count + 1 if alternate and index == 0 else index, size)
        path = source / f"{index:04d}.bin"
        path.write_bytes(body)
        os.utime(path, ns=(STAMP, STAMP))
        allowed.add((path.relative_to(root).as_posix(), _digest(body)))
    allowed.add(("input/0000.bin", _digest(_body(count, size))))
    prior, work = source / "prior", root / "work"
    prior.mkdir()
    work.mkdir()
    # For small files these exactly match the edited first input. A digest
    # alone must never confer membership.
    (prior / "note.txt").write_bytes(_body(count, min(size, 1024)))
    (work / "seed.txt").write_bytes(_body(count, min(size, 1024)))
    for denied in (
        source / ".env.local", source / "proxy-events.jsonl", prior / wire.RUN_RECORD,
        prior / "checklist.lock", prior / "sandbox-activity.txt", work / wire.RUN_RECORD,
        work / "checklist.lock", root / "ungranted.txt",
    ):
        denied.write_bytes(b"excluded fixture")
    (source / "link").symlink_to(root / "ungranted.txt")
    return _Grant(_Project(root, frozenset(allowed)), source)


def _sequence(work: Path, count: int, size: int) -> Iterator[tuple[str, _Grant]]:
    first = _create(work / "one", count, size)
    path = first.target / "0000.bin"
    yield "initial", first
    yield "unchanged", first
    os.utime(path, ns=(STAMP - 10**9, STAMP - 10**9))
    yield "timestamp", first
    stamp = path.stat().st_mtime_ns
    path.write_bytes(_body(count, size))
    os.utime(path, ns=(stamp, stamp))
    yield "edited", first
    held = work / "withheld"
    path.rename(held)
    yield "deleted", first
    held.rename(path)
    yield "restored", first
    yield "excluded", _Grant(first.project, first.target, omit=frozenset({path}))
    yield "readmitted", first
    yield "single", _Grant(first.project, path)
    yield "extra", _Grant(first.project, first.target, extra=True)
    yield "extra_repeat", _Grant(first.project, first.target, extra=True)
    yield "revoked", first
    yield "other_project", _create(work / "two", count, size, alternate=True)
    yield "return", first


def _check_view(label: str, grant: _Grant, count: int, size: int, view: dict[str, _File], row: dict) -> None:
    expected = {f"input/{i:04d}.bin" for i in range(count)}
    if label in ("deleted", "excluded"):
        expected.remove("input/0000.bin")
    if label == "single":
        expected = {"input/0000.bin"}
    eligible = len(expected)
    if grant.extra:
        expected.update(("input/prior/note.txt", "work/seed.txt"))
    _require(set(view) == expected and row["retained"] == eligible)
    for name, item in view.items():
        _require(item.mtime == (grant.project.root / name).stat().st_mtime_ns)
        # Check against the generated fixture as well as the two transfers.
        if FIXTURE_NAME.fullmatch(name):
            code = int(Path(name).stem)
            if code == 0 and label not in ("initial", "unchanged", "timestamp"):
                code = count + 1 if label == "other_project" else count
            _require(item.data == _body(code, size))
        else:
            _require(item.data == _body(count, min(size, 1024)))
    hits = {
        "unchanged": count, "timestamp": count, "edited": count - 1, "deleted": count - 1,
        "restored": count - 1, "excluded": count - 1, "readmitted": count - 1, "extra_repeat": count,
    }.get(label, 0)
    _require(row["hits"] == hits and row["bytes_to_restore"] == hits * size)
    _require(row["body_bytes"] == eligible * size + (2 * min(size, 1024) if grant.extra else 0))
    _require(row["body_bytes"] == row["hypothetical_miss_bytes"] + row["bytes_to_restore"])


def _local(work: Path, repetitions: int) -> dict:
    profiles: dict[str, dict[str, dict]] = {}
    for layout, (count, size) in benchmark.LAYOUTS.items():
        observations: dict[str, list[dict]] = {}
        for _ in range(repetitions):
            with tempfile.TemporaryDirectory(dir=work) as base:
                experiment = _Comparison()
                try:
                    for label, grant in _sequence(Path(base), count, size):
                        view, row = experiment.compare(grant)
                        _check_view(label, grant, count, size, view, row)
                        observations.setdefault(label, []).append(row)
                        del view
                finally:
                    experiment.previous = None
        profiles[layout] = {}
        for label, samples in observations.items():
            timings = ("full_read_ms", "comparison_ms")
            counts = {k: v for k, v in samples[0].items() if k not in timings}
            _require(all(all(row[k] == v for k, v in counts.items()) for row in samples))
            profiles[layout][label] = {
                **counts, **{k: _stats([s[k] for s in samples]) for k in timings},
            }
    return {"profiles": profiles, "equivalent_views": repetitions * sum(len(v) for v in profiles.values())}


def _guests(machine: AgentVM, work: Path, repetitions: int) -> dict:
    """Check visible state in real cold guests over the unchanged full transport."""
    _require(repetitions == 1)
    count, size = benchmark.LAYOUTS["small"]
    seen: set[bytes] = set()
    labels: list[str] = []
    comparison = _Comparison()
    with socket.socket(socket.AF_UNIX) as sink:
        # Satisfy the runner's fixed destination requirement. No listener,
        # model client or token exists. A connection attempt fails the test.
        destination = work / "llm-child.sock"
        sink.bind(str(destination))
        for label, grant in _sequence(work, count, size):
            view, row = comparison.compare(grant)
            _check_view(label, grant, count, size, view, row)
            if label not in GUEST_CASES:
                continue
            print(f"Full transfer check, {label}", file=sys.stderr, flush=True)
            rows = [[Path(name).name, item.mtime, len(item.data), _digest(item.data).hex()]
                    for name, item in sorted(view.items())]
            request = {"workload": "snapshot-view", "target": str(grant.target),
                       "view": _digest(json.dumps(rows).encode()).hex()}
            pins = {path: _pin(path) for path in (grant.target, *(grant.project.root / n for n in view))}
            with benchmark._observe(machine, {}):
                result = runner.run_agent_vm(
                    [wire.AGENT], target=grant.target, prompt=json.dumps(request), timeout=240,
                    env={}, proxy_hosts=[], caller_label="snapshot-check", dispatcher=destination,
                    recheck=lambda: any(_pin(p) != pin for p, pin in pins.items()),
                )
            identity = result.stdout.encode()
            _require(result.returncode == 0 and not result.stderr
                     and BOOT_ID.fullmatch(identity) is not None and identity not in seen)
            seen.add(identity)
            labels.append(label)
    _require(tuple(labels) == GUEST_CASES and len(seen) == len(labels))
    return {"cases": labels, "confirmed_boots": len(seen), "surviving_guest_groups": 0,
            "transfer": "full", "cache_enabled": False}


def evaluate(repetitions: int) -> dict:
    summary = {"schema": 1, "mode": "generated", "cache_enabled": False}
    if not 1 <= repetitions <= 10:
        return dict(summary, status="refused")
    try:
        with tempfile.TemporaryDirectory(prefix="vm-input-") as directory:
            work = Path(directory).resolve()
            home = work / "home"
            home.mkdir(mode=0o700)
            with patch.dict(os.environ, {
                "HOME": str(home), "TMPDIR": str(work), "PATH": os.defpath,
                "XDG_DATA_HOME": str(home / "data"), "RAPTOR_DIR": str(benchmark.acceptance.ROOT),
            }, clear=True):
                metrics = _local(work, repetitions)
        return dict(summary, status="passed", repetitions=repetitions, **metrics)
    except (Exception, SandboxSetupError):
        return dict(summary, status="failed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repetitions", type=int)
    parser.add_argument("--guest-check", action="store_true")
    parser.add_argument("--trusted-commit")
    parser.add_argument("--emulated", action="store_true")
    parser.add_argument("--tcg-qemu", type=Path)
    opts = parser.parse_args()
    try:
        if opts.guest_check:
            if opts.repetitions is not None or not opts.trusted_commit:
                parser.error("Guest checks require a trusted commit and run a fixed sequence")
            result = benchmark._run_probe(opts.trusted_commit, 1, opts.emulated, opts.tcg_qemu, _guests)
        else:
            if opts.trusted_commit or opts.emulated or opts.tcg_qemu:
                parser.error("VM settings require --guest-check")
            result = evaluate(3 if opts.repetitions is None else opts.repetitions)
    except KeyboardInterrupt:
        result = {"status": "failed"}
    print(json.dumps(result, allow_nan=False, sort_keys=True))
    return {"passed": 0, "unavailable": 2, "refused": 3, "failed": 1}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
