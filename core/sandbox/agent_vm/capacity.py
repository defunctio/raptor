"""Per-operator admission for fixed-size one-shot guests on a local filesystem."""

from __future__ import annotations

import fcntl
import os
import re
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from core.sandbox.errors import SandboxSetupError
from core.source.streams import owned_fd

from .protocol import remaining

GUEST_MIB = 3072
VCPUS = 2
MAX_GUESTS = "RAPTOR_CC_VM_MAX_GUESTS"
_MAX_WAITING = 256
_ROOT = Path("/tmp")
_CGROUP = Path("/sys/fs/cgroup")
_MARKER = re.compile(r"([wa])-([1-9][0-9]{0,18})-([1-9][0-9]{0,2})")
_lease: ContextVar[tuple[int, int] | None] = ContextVar("agent_vm_lease", default=None)
_queue_fds: set[int] = set()
_fork_lock = threading.Lock()
_fork_owner: int | None = None


def _before_fork() -> None:
    global _fork_owner
    _fork_lock.acquire()
    _fork_owner = threading.get_ident()


def _after_fork_parent() -> None:
    global _fork_owner
    # A first import during another before-hook can register the after-hooks
    # too late to run our own before-hook. Never release another thread's lock.
    if _fork_owner == threading.get_ident():
        _fork_owner = None
        _fork_lock.release()


def _after_fork_child() -> None:
    """Unrelated non-exec children must never pin a gate or a ticket."""
    global _fork_lock, _fork_owner
    try:
        # Close only our copies. LOCK_UN would release the parent's lock.
        for fd in _queue_fds:
            os.close(fd)
        _queue_fds.clear()
        _fork_owner = None
        _fork_lock = threading.Lock()
    except BaseException:
        # Python ignores exceptions from fork hooks. Don't continue with
        # uncertain ownership of the parent's descriptor numbers.
        os._exit(126)


# A plain exec of the supervisor uses pass_fds, without a Python preexec
# callback. Its intentional copy survives the worker until teardown.
os.register_at_fork(before=_before_fork, after_in_parent=_after_fork_parent,
                    after_in_child=_after_fork_child)


@dataclass(frozen=True)
class Reservation:
    slots: int
    queue_seconds: float


def _quota(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return "max"


def _resources() -> tuple[int, int]:
    cpus = os.cpu_count() or 0
    memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    if sys.platform == "linux":
        cpus = min(cpus, len(os.sched_getaffinity(0)))
        # A systemd service can be constrained below the cgroup mount root.
        groups = [_CGROUP]
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            if line.startswith("0::/"):
                relative = Path(line[4:])
                if not relative.is_absolute() and ".." not in relative.parts:
                    for part in relative.parts:
                        groups.append(groups[-1] / part)
        for group in groups:
            ram = _quota(group / "memory.max")
            if ram != "max":
                memory = min(memory, int(ram))
            cpu = _quota(group / "cpu.max").split()
            if not cpu:
                raise ValueError
            if cpu[0] != "max":
                quota, period = map(int, cpu)
                if period <= 0 or quota < 0:
                    raise ValueError
                cpus = min(cpus, quota // period)
    return cpus, memory // (1024 * 1024)


def operator_env() -> dict[str, str]:
    """The only host capacity setting to preserve in clean probe environments."""
    cap = os.environ.get(MAX_GUESTS)
    if cap is None:
        return {}
    if not re.fullmatch("[1-9][0-9]{0,2}", cap) or int(cap) > 256:
        raise SandboxSetupError(f"Set {MAX_GUESTS} to an integer between 1 and 256")
    return {MAX_GUESTS: cap}


def limit() -> int:
    """Reserve a logical CPU and 1 GiB for the host plus 512 MiB per QEMU."""
    cap = int(operator_env().get(MAX_GUESTS, "256"))
    try:
        cpus, memory = _resources()
    except (OSError, ValueError) as exc:
        raise SandboxSetupError("Cannot determine agent VM host capacity") from exc
    slots = min(cap, (cpus - 1) // VCPUS, (memory - 1024) // (GUEST_MIB + 512))
    if slots < 1:
        raise SandboxSetupError("A guest requires at least 3 logical CPUs and 4608 MiB including headroom")
    return slots


def supervisor_fds() -> tuple[int, ...]:
    """The supervisor holds this lease until QEMU is reaped, even on worker loss."""
    lease = _lease.get()
    return (lease[1],) if lease is not None and lease[0] == os.getpid() else ()


def _open(directory: int, name: str, flags: int = 0) -> int:
    fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | flags, 0o600, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size):
            raise SandboxSetupError("Unsafe agent VM capacity marker")
    except BaseException:
        os.close(fd)
        raise
    if fd < 3:
        with owned_fd(fd):
            return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
    return fd


@contextmanager
def _queue_fd(name: Path | str, parent: int | None = None, flags: int = 0) -> Iterator[int]:
    """Serialize both edges of descriptor ownership against fork, never a queue wait."""
    owner = os.getpid()

    def close(fd: int) -> None:
        # A child unwinding an inherited stack may already have reused fd.
        if owner == os.getpid():
            with _fork_lock:
                _queue_fds.remove(fd)
                os.close(fd)

    with _fork_lock:
        if parent is None:
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        else:
            fd = _open(parent, str(name), flags)
        _queue_fds.add(fd)
    with owned_fd(fd, close_fd=close):
        yield fd


def _lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _live(directory: int, own: str) -> tuple[list[int], list[int], int]:
    """Only the gate holder can register, rename or sweep abandoned tickets."""
    waiting: list[int] = []
    active: list[int] = []
    last = 0
    for name in os.listdir(directory):
        if name == "gate":
            continue
        marker = _MARKER.fullmatch(name)
        if not marker:
            raise SandboxSetupError("Invalid agent VM capacity directory")
        if name != own:
            with _queue_fd(name, directory) as other:
                if _lock(other):
                    os.unlink(name, dir_fd=directory)
                    continue
        state, sequence, slots = marker.groups()
        last = max(last, int(sequence))
        if state == "w":
            waiting.append(int(sequence))
        else:
            active.append(int(slots))
    return waiting, active, last


def _admit(stack: ExitStack, slots: int, deadline: float, check: Callable[[], None] | None) -> tuple[int, int]:
    path = _ROOT / f".raptor-vm-capacity-{os.geteuid()}"
    path.mkdir(mode=0o700, exist_ok=True)
    directory = stack.enter_context(_queue_fd(path))
    info = os.fstat(directory)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise SandboxSetupError("Unsafe agent VM capacity directory")
    gate = stack.enter_context(_queue_fd("gate", directory, os.O_CREAT))
    own = ""
    ticket = lease = 0
    while True:
        if check:
            check()
        remaining(deadline)
        if _lock(gate):
            try:
                waiting, active, last = _live(directory, own)
                if not own:
                    if len(waiting) >= _MAX_WAITING:
                        raise SandboxSetupError("Agent VM queue full")
                    ticket = last + 1
                    own = f"w-{ticket}-{slots}"
                    lease = stack.enter_context(_queue_fd(own, directory, os.O_CREAT | os.O_EXCL))
                    if not _lock(lease):
                        raise SandboxSetupError("Cannot acquire agent VM capacity ticket")
                    waiting.append(ticket)
                if ticket == min(waiting):
                    # Quotas, affinity or the operator ceiling can change
                    # during contention. Keep active callers' stricter limits.
                    slots = limit()
                    if len(active) < min([slots, *active]):
                        if check:
                            check()
                        remaining(deadline)
                        os.rename(own, f"a-{ticket}-{slots}", src_dir_fd=directory, dst_dir_fd=directory)
                        return lease, slots
            finally:
                fcntl.flock(gate, fcntl.LOCK_UN)
        time.sleep(min(0.05, remaining(deadline)))


@contextmanager
def reserve(deadline: float, check: Callable[[], None] | None = None) -> Iterator[Reservation]:
    """FIFO by registration. Closing the last descriptor releases a slot exactly once."""
    started = time.monotonic()
    slots = limit()
    with ExitStack() as stack:
        try:
            lease, slots = _admit(stack, slots, deadline, check)
        except TimeoutError:
            raise
        except OSError as exc:
            raise SandboxSetupError("Cannot access the agent VM capacity queue") from exc
        token = _lease.set((os.getpid(), lease))
        try:
            yield Reservation(slots, time.monotonic() - started)
        finally:
            # Never explicitly unlock the lease. The supervisor can still own a
            # duplicate after abrupt worker termination or during teardown.
            _lease.reset(token)
