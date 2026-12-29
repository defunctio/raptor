"""Bounded one-way snapshots and create-only publication of guest reports."""

from __future__ import annotations

import os
import stat
import struct
import unicodedata
from collections.abc import Callable
from pathlib import Path

from core.source.beneath import open_dir_beneath
from core.source.streams import open_owned_fd, owned_fd

from . import protocol as wire

MAX_INPUT = 512 * 1024 * 1024
MAX_ENTRIES = 150_000
MAX_REPORTS = 4096
MAX_OUTPUT = 64 * 1024 * 1024
_SKIP = frozenset({
    ".git", ".svn", ".hg", ".aws", ".ssh", ".gnupg", ".config", ".claude",
    ".claude.json", ".mcp.json", ".venv", "__pycache__", ".netrc", ".npmrc",
})
_RESERVED = frozenset({
    "proxy-events.jsonl", "proxy-events.count.json", "cc-proxy-spend.json",
    "credential-posture.json", "sandbox-summary.json", "sandbox-events.jsonl",
    "sandbox-audit-degraded.json", "egress-summary.json", "sandbox-activity.txt",
    "events.jsonl", "dispatch-child-tail.log", "agent-vm.jsonl",
})
# A skill may consume these handoffs when staged by the parent. It cannot
# manufacture one on the host if the operator did not supply it.
_HOST_FILES = _RESERVED | {
    "pipeline-config-overrides.json", "parent-checklist-pointer.json",
    "selected-findings.json", "validate-postpass.json",
}


def open_root(path: Path) -> int:
    """Pin an already canonicalised directory, including all ancestors."""
    if (not path.is_absolute() or ".." in path.parts or path.anchor != "/"
            or path == Path("/") or Path.home().is_relative_to(path)):
        raise wire.ProtocolError("unsafe VM input or output root")
    return open_dir_beneath(Path("/"), path.relative_to("/"))


def snapshot(
    roots: dict[Path, int], send: Callable[[bytes, bytes], None], *,
    exclude: set[Path], deadline: float,
) -> None:
    """Do not follow links or open special files, even under concurrent swaps."""
    remaining = MAX_INPUT
    entries = MAX_ENTRIES

    def visit(base: Path, directory: int, device: int, depth: int) -> None:
        nonlocal remaining, entries
        if depth > 64:
            raise wire.ProtocolError("VM input depth limit exceeded")
        with os.scandir(directory) as children:
            for child in children:
                wire.remaining(deadline)
                entries -= 1
                if entries < 0:
                    raise wire.ProtocolError("VM input entry limit exceeded")
                path = base / child.name
                key = child.name.casefold()
                if (key in _SKIP or key in _RESERVED or key.startswith((".env", ".raptor-"))
                        or path in exclude or path in roots):
                    continue
                info = child.stat(follow_symlinks=False)
                if info.st_dev != device:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    with owned_fd(os.open(
                        child.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY,
                        dir_fd=directory,
                    )) as sub:
                        if not os.path.samestat(info, os.fstat(sub)):
                            raise wire.ProtocolError("VM input directory changed")
                        visit(path, sub, device, depth + 1)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    name = os.fsencode(path)
                    if len(name) > 4096 or info.st_size > min(wire.MAX_FILE, remaining):
                        raise wire.ProtocolError("VM input file or byte limit exceeded")
                    with open_owned_fd(os.open(
                        child.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=directory,
                    ), "rb") as src:
                        current = os.fstat(src.fileno())
                        if (not os.path.samestat(info, current) or current.st_nlink != 1
                                or not stat.S_ISREG(current.st_mode)):
                            raise wire.ProtocolError("VM input file changed")
                        data = src.read(info.st_size + 1)
                        if len(data) != info.st_size:
                            raise wire.ProtocolError("VM input size changed")
                        after = os.fstat(src.fileno())
                        if (after.st_nlink != 1 or after.st_size != info.st_size
                                or after.st_mtime_ns != info.st_mtime_ns
                                or after.st_ctime_ns != info.st_ctime_ns):
                            raise wire.ProtocolError("VM input changed during copy")
                    if not -(1 << 63) <= info.st_mtime_ns < 1 << 63:
                        raise wire.ProtocolError("unsupported VM input timestamp")
                    remaining -= len(data)
                    send(b"F", wire.MTIME.pack(info.st_mtime_ns) + name)
                    send(b"B", data)

    for root, fd in roots.items():
        visit(root, fd, os.fstat(fd).st_dev, 0)
    send(b"F", b"")


def _report_path(raw: bytes) -> Path:
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise wire.ProtocolError("invalid VM report path encoding") from None
    parts = text.split("/")
    path = Path(text)
    if (not 0 < len(raw) <= 1024 or len(parts) > 16 or "\\" in text
            or any(not p or p.startswith(".") or len(p.encode()) > 255 for p in parts)
            or not text.isprintable() or path.suffix not in wire.REPORT_SUFFIXES
            or parts[0].casefold() in _HOST_FILES):
        raise wire.ProtocolError("refused unsafe VM report path")
    return path


def _name_key(path: Path) -> str:
    return unicodedata.normalize("NFD", str(path)).casefold()


class Result:
    """Treat even root in the guest as hostile. No archive extraction on the host."""

    def __init__(self, *, allow_reports: bool) -> None:
        self.allow_reports = allow_reports
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.status: int | None = None
        self._reports: dict[Path, bytearray] = {}
        self._names: set[str] = set()
        self._current: bytearray | None = None
        self._total = 0

    def receive(self, tag: bytes, data: bytes) -> bool:
        if self.status is not None:
            raise wire.ProtocolError("data after VM result")
        if self._current is not None:
            if tag != b"B":
                raise wire.ProtocolError("incomplete VM report")
            self._total += len(data)
            if self._total > MAX_OUTPUT or len(self._current) + len(data) > wire.MAX_FILE:
                raise wire.ProtocolError("VM report byte limit exceeded")
            if data:
                self._current.extend(data)
            else:
                self._current = None
        elif tag in (b"1", b"2"):
            stream = self.stdout if tag == b"1" else self.stderr
            if len(stream) + len(data) > wire.MAX_STREAM:
                raise wire.ProtocolError("VM output stream limit exceeded")
            stream.extend(data)
        elif tag == b"F" and self.allow_reports:
            path = _report_path(data)
            key = _name_key(path)
            if key in self._names or len(self._names) >= MAX_REPORTS:
                raise wire.ProtocolError("duplicate or excessive VM reports")
            self._names.add(key)
            self._current = self._reports[path] = bytearray()
        elif tag == b"R" and len(data) == 4:
            self.status, = struct.unpack("!i", data)
            return True
        else:
            raise wire.ProtocolError("invalid VM response")
        return False

    def publish(self, root: int) -> None:
        """Publish only after complete, successful execution and VM teardown.

        Create fresh directories and files relative to the pinned run fd.
        No overwrites, deletions, guest modes, symlinks or traversal of an
        existing subdirectory. Refuse collisions before writing any files.
        """
        if self.status != 0:
            return
        dirs = {d for p in self._reports for d in p.parents if d.parts}
        # Reject file/directory and directory/directory aliases before any
        # writes, including on a case-insensitive or normalising host.
        directory_keys = {_name_key(d) for d in dirs}
        if len(directory_keys) != len(dirs) or directory_keys.intersection(self._names):
            raise wire.ProtocolError("conflicting VM report names")
        for top in {p.parts[0] for p in self._reports}:
            try:
                os.stat(top, dir_fd=root, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise wire.ProtocolError("VM report would replace a host file")

        def write(path: Path, parent: int, index: int) -> None:
            name = path.parts[index]
            if index == len(path.parts) - 1:
                with open_owned_fd(os.open(
                    name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600, dir_fd=parent,
                ), "wb") as dst:
                    dst.write(self._reports[path])
                return
            directory = Path(*path.parts[:index + 1])
            if directory in dirs:
                os.mkdir(name, mode=0o700, dir_fd=parent)
                dirs.remove(directory)
            with owned_fd(os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent,
            )) as sub:
                write(path, sub, index + 1)

        for path in self._reports:
            write(path, root, 0)
