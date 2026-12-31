"""Optional local VM activity. One replaceable, redacted sample per delegation.

The publisher owns an advisory lock on its latest sample. A reader can
distinguish a quiet guest from a dead writer without sending heartbeats,
probing PIDs, talking to a guest or contacting the provider.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard

from core.config.vm_state import private_directory
from core.llm.cost import sanitize_cost
from core.source.streams import owned_fd

if TYPE_CHECKING:
    from .records import Trace

OPTION = "RAPTOR_CC_VM_ACTIVITY"
MAX_JOBS = 512
MAX_BYTES = 4096
KEEP_SECONDS = 24 * 3600
_PROGRESS_NS = 500_000_000
_JOB = re.compile("[0-9a-f]{32}[.]json")
_TEMP = re.compile(r"[.]sample-[a-z0-9_]{8,32}")
_INVALID = (OSError, ValueError, TypeError, KeyError, OverflowError, RuntimeError)
_logger = logging.getLogger(__name__)


def _check(valid: bool) -> None:
    if not valid:
        raise ValueError("Invalid VM activity")


def _amount(value: object) -> TypeGuard[float | int]:
    return type(value) in (int, float) and value == sanitize_cost(value) and value <= 1e12


def _count(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 <= value < 2**53


def _project(data: dict) -> dict:
    """Rebuild from known fields on both sides of the private directory."""
    from . import capacity, protocol, records, transfer

    _check(type(data) is dict and type(data["schema"]) is int and data["schema"] == 1)
    phase = data["phase"]
    _check(type(phase) is str and phase in (*records.PHASES, "stopped"))
    _check(type(data["sample_ns"]) is int and 0 <= data["sample_ns"] < 2**63)
    _check(type(data["linked"]) is bool)
    _check(data["usd"] is None or _amount(data["usd"]))
    _check(data["requests"] is None or _count(data["requests"]))
    metrics = records.project(data["record"], in_progress=phase != "stopped")
    _check(metrics["vcpus"] == capacity.VCPUS and metrics["guest_mib"] == capacity.GUEST_MIB)
    _check(metrics["slot_limit"] <= 256 and metrics["input_bytes"] <= transfer.MAX_INPUT)
    _check(metrics["output_bytes"] <= 2 * protocol.MAX_STREAM + transfer.MAX_OUTPUT)
    return {
        "schema": 1, "sample_ns": data["sample_ns"], "phase": phase,
        "linked": data["linked"], "requests": data["requests"], "usd": data["usd"],
        "record": metrics,
    }


def _private_file(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and info.st_nlink == 1 and not info.st_mode & 0o077 and info.st_size <= MAX_BYTES)


def _idle(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _open(path: Path) -> int:
    _check(_private_file(path.lstat()))
    return os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)


def _trim(directory: Path) -> None:
    """Retire old inactive rows after publishing. Never wait for a cleaner.

    A burst can temporarily exceed the history window. The next writer
    trims it again. The reader always prioritizes live rows and caps output.
    """
    with owned_fd(os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        cutoff = time.time() - KEEP_SECONDS
        samples = []
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= 2 * MAX_JOBS:
                    break
                if _JOB.fullmatch(entry.name) or _TEMP.fullmatch(entry.name):
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if _private_file(info):
                        samples.append((info.st_mtime_ns, Path(entry.path)))
        count = sum(1 for _, path in samples if _JOB.fullmatch(path.name))
        for modified, path in sorted(samples):
            temporary = bool(_TEMP.fullmatch(path.name))
            if modified >= cutoff * 1e9:
                if count <= MAX_JOBS:
                    break
                if temporary:
                    continue
            try:
                with owned_fd(_open(path)) as fd:
                    info = os.fstat(fd)
                    if (_idle(fd) and _private_file(info) and info.st_mtime_ns == modified
                            and os.path.samestat(info, path.lstat())):
                        path.unlink()
                        count -= int(not temporary)
            except FileNotFoundError:
                continue


def publisher() -> Publisher | None:
    return Publisher() if os.environ.get(OPTION) == "1" else None


class Publisher:
    """Use a private booking handle or an unrelated random name. Neither goes to the client."""

    def __init__(self) -> None:
        self.booking: str | None = None
        self._path: Path | None = None
        self._fd: int | None = None
        self._next = 0
        self._warned = False
        self._requests: int | None = None
        self._usd: float | None = None

    def account(self, requests: object, amount: object) -> None:
        if _count(requests):
            self._requests = requests
        if _amount(amount):
            self._usd = float(amount)

    def close(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            with contextlib.suppress(OSError):
                os.close(fd)

    def _replace(self, data: bytes) -> None:
        _check(len(data) <= MAX_BYTES)
        directory = private_directory("vm-activity", create=True)
        first = self._path is None
        path = self._path or directory / ((self.booking or secrets.token_hex(16)) + ".json")
        _check(path.parent == directory and _JOB.fullmatch(path.name) is not None)
        if first:
            _check(not os.path.lexists(path))
            # Bound work even if the operator directory is damaged. Temporary
            # files count too, so a stalled cleaner cannot fill the volume.
            with os.scandir(directory) as entries:
                for index, _ in enumerate(entries):
                    if index >= 2 * MAX_JOBS - 1:
                        _trim(directory)
                        raise ValueError("VM activity directory full")
        fd, name = tempfile.mkstemp(dir=directory, prefix=".sample-")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _check(os.write(fd, data) == len(data))
            if self._fd is not None:
                _check(os.path.samestat(os.fstat(self._fd), path.lstat()))
            os.replace(name, path)
        except BaseException:
            os.close(fd)
            Path(name).unlink(missing_ok=True)
            raise
        self.close()
        self._path = path
        self._fd = fd
        if first:
            with contextlib.suppress(*_INVALID):
                _trim(directory)

    def update(self, trace: Trace, *, progress: bool = False, final: dict | None = None) -> None:
        """A missing or full telemetry store cannot change the delegation result."""
        now = time.monotonic_ns()
        if progress and now < self._next:
            return
        self._next = now + _PROGRESS_NS
        try:
            sample = _project({
                "schema": 1, "sample_ns": now, "phase": trace.phase if final is None else "stopped",
                "linked": self.booking is not None, "usd": self._usd, "requests": self._requests,
                "record": final if final is not None else trace.measurements(now, None),
            })
            self._replace(json.dumps(sample, allow_nan=False, separators=(",", ":")).encode("ascii"))
        except _INVALID:
            self.close()
            if not self._warned:
                _logger.warning("VM activity sample unavailable")
                self._warned = True
        finally:
            if final is not None:
                self.close()


def _read(path: Path) -> tuple[dict, bool, os.stat_result]:
    # A writer may rotate the file between directory enumeration and locking.
    # Retry once rather than rendering the previous inode as a dead worker.
    for _ in range(2):
        with owned_fd(_open(path)) as fd:
            info = os.fstat(fd)
            held = not _idle(fd)
            if not os.path.samestat(info, path.lstat()):
                continue
            _check(_private_file(info))
            raw = os.read(fd, MAX_BYTES + 1)
            _check(len(raw) == info.st_size)
            return _project(json.loads(raw)), held, info
    raise ValueError("VM activity changed during read")


def _view(path: Path, salt: bytes) -> dict | None:
    from core.llm.dispatcher.vm_settlement import observed_cost

    data, held, info = _read(path)
    phase = data["phase"]
    delta = time.monotonic_ns() - data["sample_ns"]
    active = phase != "stopped" and held and delta >= 0
    if not active and info.st_mtime < time.time() - KEEP_SECONDS:
        return None
    record = data["record"]
    durations = record["durations_ns"]
    if active:
        durations[phase] += delta
    status, amount = record["settlement"], data["usd"]
    missing = False
    if data["linked"] and not active:
        try:
            cost, status = observed_cost(path.stem)
            _check(_amount(cost))
            # An interrupted booking starts at zero even when no provider
            # measurement exists. Do not turn missing evidence into a price.
            if amount is not None or cost or status != "unavailable":
                amount = max(cost, amount or 0)
        except _INVALID:
            missing = True
            status = "unavailable"
    return {
        "id": hashlib.sha256(salt + path.stem.encode("ascii")).hexdigest()[:16],
        "phase": phase, "stale": phase != "stopped" and not active,
        "updated_ms": int(info.st_mtime * 1000),
        "durations_ms": {name: ns // 1_000_000 for name, ns in durations.items()},
        "elapsed_ms": sum(durations.values()) // 1_000_000,
        "accelerator": record["accelerator"], "vcpus": record["vcpus"], "guest_mib": record["guest_mib"],
        "slot_limit": record["slot_limit"], "input_bytes": record["input_bytes"],
        "output_bytes": record["output_bytes"], "exit_reason": record["exit_reason"],
        "cleanup": record["cleanup"], "settlement": status, "usd": amount,
        "requests": data["requests"], "booking_missing": missing,
    }


def snapshot(salt: bytes) -> dict:
    """Read only existing opted-in records. Never return paths, handles or exceptions."""
    jobs: list[dict] = []
    state = "ok"
    skipped = 0
    try:
        directory = private_directory("vm-activity", create=False)
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= 2 * MAX_JOBS:
                    state = "limited"
                    break
                if not _JOB.fullmatch(entry.name):
                    continue
                try:
                    job = _view(Path(entry.path), salt)
                except FileNotFoundError:
                    # Retention can retire a terminal row during a refresh.
                    continue
                except _INVALID:
                    skipped += 1
                    continue
                if job is not None:
                    jobs.append(job)
    except FileNotFoundError:
        state = "missing"
    except _INVALID:
        state = "unavailable"
    jobs.sort(key=lambda j: (j["phase"] == "stopped", j["stale"], -j["updated_ms"], j["id"]))
    if len(jobs) >= MAX_JOBS:
        state = "limited"
    return {
        "schema": 1, "state": state, "skipped": skipped, "jobs": jobs[:MAX_JOBS],
        "now_ms": int(time.time() * 1000),
    }
