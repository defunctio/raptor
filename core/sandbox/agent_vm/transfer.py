"""Bounded one-way snapshots and create-only publication of guest reports."""

from __future__ import annotations

import os
import stat
import struct
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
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


def _skip(name: str) -> bool:
    key = name.casefold()
    return key in _SKIP or key in wire.RESERVED or key.startswith((".env", ".raptor-"))


def protected_objects(paths: Iterable[Path]) -> frozenset[tuple[int, int]]:
    """Reject credential grants and retain denied identities for the whole walk.

    The active launch holds RAPTOR's registered key and config identities.
    Check locations too, including missing files, overrides and the default
    location after an override is removed. Never send a path in an error.
    """
    from core.sandbox._protected_paths import legacy_config_to_hide
    from core.security.config_location import config_location, key_folder_locations

    paths = tuple(paths)
    denied: set[tuple[int, int]] = set()
    for location in (config_location(), *key_folder_locations()):
        if any(location.covered_by(path) or path.is_relative_to(location.folder)
               for path in paths):
            raise wire.ProtocolError("VM grant overlaps a protected credential location")
        denied.update(location.identities)
    legacy = legacy_config_to_hide()
    if legacy:
        denied.update(legacy.identities)
        if any(path.is_relative_to(legacy.cover) for path in paths):
            raise wire.ProtocolError("VM grant overlaps a protected credential location")
    return frozenset(denied)


def check_identity(info: os.stat_result, denied: frozenset[tuple[int, int]]) -> None:
    if (info.st_dev, info.st_ino) in denied:
        raise wire.ProtocolError("VM grant reaches a protected credential object")


def open_root(path: Path, *, allow_file: bool = False) -> int:
    """Pin an absolute grant without granting siblings of a single-file target."""
    if (not path.is_absolute() or ".." in path.parts or path.anchor != "/"
            or path == Path("/") or Path.home().is_relative_to(path)
            or any(_skip(part) for part in path.parts)):
        raise wire.ProtocolError("unsafe VM input or output root")
    if not allow_file:
        return open_dir_beneath(Path("/"), path.relative_to("/"))
    with owned_fd(open_dir_beneath(Path("/"), path.parent.relative_to("/"))) as parent:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            flags = os.O_DIRECTORY
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.parent != Path("/"):
            flags = os.O_NONBLOCK
        else:
            raise wire.ProtocolError("unsafe VM target type")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | flags, dir_fd=parent)
        try:
            if not os.path.samestat(info, os.fstat(fd)):
                raise wire.ProtocolError("VM target changed while opening")
            return fd
        except BaseException:
            os.close(fd)
            raise


def _read_file(fd: int, info: os.stat_result, remaining: int) -> bytes:
    """Consume an owned descriptor and verify its identity and size around the read."""
    with open_owned_fd(fd, "rb") as src:
        current = os.fstat(src.fileno())
        if (not os.path.samestat(info, current) or current.st_nlink != 1
                or not stat.S_ISREG(current.st_mode)):
            raise wire.ProtocolError("VM input file changed")
        if info.st_size > min(wire.MAX_FILE, remaining):
            raise wire.ProtocolError("VM input file or byte limit exceeded")
        data = src.read(info.st_size + 1)
        after = os.fstat(src.fileno())
        if (len(data) != info.st_size or after.st_nlink != 1 or after.st_size != info.st_size
                or after.st_mtime_ns != info.st_mtime_ns or after.st_ctime_ns != info.st_ctime_ns):
            raise wire.ProtocolError("VM input changed during copy")
    return data


@dataclass
class ProjectChecklists:
    """Bounded, verified input prepared before starting a protected child."""

    slots: dict[Path, tuple[os.stat_result, bytes] | None] = field(default_factory=dict)
    sources: set[tuple[int, int]] = field(default_factory=set)
    entries: int = 0


def prepare_checklists(
    roots: dict[Path, int], target: Path, denied: frozenset[tuple[int, int]], deadline: float,
) -> ProjectChecklists:
    """Recognize only RAPTOR's exact project link in declared run directories.

    The link itself never authorizes a parent read. The project's registry
    and the run's pin must independently agree on its containing directory.
    """
    from core.run.pin import pin_project_dir

    approved = ProjectChecklists()
    remaining = MAX_INPUT
    for run, fd in roots.items():
        if run == target:
            continue
        try:
            info = os.stat("checklist.json", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISLNK(info.st_mode):
            continue
        if os.readlink("checklist.json", dir_fd=fd) != "../checklist.json":
            raise wire.ProtocolError("unrecognized VM checklist link")
        project = pin_project_dir(run)
        if project is None or project.resolve(strict=True) != run.parent:
            raise wire.ProtocolError("unverified VM project inventory")
        slot = _project_inventory(run, fd, target, denied, remaining, approved, deadline)
        if slot is not None:
            if len(slot[1]) > min(wire.MAX_FILE, remaining):
                raise wire.ProtocolError("VM project inventory exceeds snapshot budget")
            remaining -= len(slot[1])
        approved.slots[run] = slot
    return approved


def _project_inventory(
    run: Path, fd: int, target: Path, denied: frozenset[tuple[int, int]],
    remaining: int, approved: ProjectChecklists, deadline: float,
) -> tuple[os.stat_result, bytes] | None:
    """Read the pinned project slot only. Never walk the project as a grant."""
    from core.inventory import CHECKLIST_DIR_NAME, CHECKLIST_INDEX_NAME, decode_checklist_snapshot
    from core.json import dumps_artifact

    slot = run.parent / "checklist.json"
    denied |= protected_objects([slot, run.parent / CHECKLIST_DIR_NAME])
    left = min(wire.MAX_FILE, remaining)
    device = os.fstat(fd).st_dev

    def read(directory: int, name: str) -> tuple[os.stat_result, bytes]:
        nonlocal left
        wire.remaining(deadline)
        approved.entries += 1
        if approved.entries > MAX_ENTRIES:
            raise wire.ProtocolError("VM input entry limit exceeded")
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        check_identity(info, denied)
        approved.sources.add((info.st_dev, info.st_ino))
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_dev != device:
            raise wire.ProtocolError("unsafe VM project inventory")
        data = _read_file(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                  dir_fd=directory), info, left)
        left -= len(data)
        return info, data

    with owned_fd(open_dir_beneath(Path("/"), run.parent.relative_to("/"))) as parent:
        if not os.path.samestat(os.fstat(fd), os.stat(run.name, dir_fd=parent, follow_symlinks=False)):
            raise wire.ProtocolError("VM project run directory changed")
        try:
            shards = os.open(CHECKLIST_DIR_NAME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                             dir_fd=parent)
        except FileNotFoundError:
            try:
                info, raw = read(parent, slot.name)
            except FileNotFoundError:
                # A first run can have the project link before its inventory
                # has been built. The slot is still owned by the host.
                return None
            document = decode_checklist_snapshot(slot, raw)
        else:
            with owned_fd(shards):
                check_identity(os.fstat(shards), denied)
                info, raw = read(shards, CHECKLIST_INDEX_NAME)
                document = decode_checklist_snapshot(
                    slot, raw, read_shard=lambda name: read(shards, name)[1],
                )
    recorded = document.get("target_path")
    if isinstance(recorded, str) and Path(recorded).is_absolute() and Path(recorded).resolve() != target:
        raise wire.ProtocolError("VM inventory belongs to a different target")
    return info, dumps_artifact(document, indent=None).encode()


def snapshot(
    roots: dict[Path, int], send: Callable[[bytes, bytes], None], *,
    exclude: set[Path], deadline: float,
    denied: frozenset[tuple[int, int]] = frozenset(),
    projects: ProjectChecklists | None = None,
) -> None:
    """Do not follow links or open special files, even under concurrent swaps."""
    # Retain the pre-boot identities as well as any locations that changed
    # during boot. A credential rename must never make the old object public.
    denied |= protected_objects(roots)
    if projects is None:
        projects = ProjectChecklists()
    if not projects.sources.isdisjoint(denied):
        raise wire.ProtocolError("VM inventory reaches a protected credential object")
    remaining = MAX_INPUT
    entries = MAX_ENTRIES - projects.entries

    def emit(path: Path, info: os.stat_result, data: bytes) -> None:
        nonlocal remaining
        name = os.fsencode(path)
        if len(name) > 4096 or len(data) > min(wire.MAX_FILE, remaining):
            raise wire.ProtocolError("VM input file or byte limit exceeded")
        if not -(1 << 63) <= info.st_mtime_ns < 1 << 63:
            raise wire.ProtocolError("unsupported VM input timestamp")
        remaining -= len(data)
        send(b"F", wire.MTIME.pack(info.st_mtime_ns) + name)
        send(b"B", data)

    def count() -> None:
        nonlocal entries
        wire.remaining(deadline)
        entries -= 1
        if entries < 0:
            raise wire.ProtocolError("VM input entry limit exceeded")

    def visit(base: Path, directory: int, device: int, depth: int) -> None:
        if depth > 64:
            raise wire.ProtocolError("VM input depth limit exceeded")
        if depth:
            # Check the pinned directory before reading any sibling of the
            # marker. Explicitly granted prior runs are walked at depth zero.
            try:
                os.stat(wire.RUN_RECORD, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                return
        with os.scandir(directory) as children:
            for child in children:
                count()
                path = base / child.name
                if not depth and base in projects.slots and child.name.casefold() in wire.INVENTORY_FILES:
                    continue
                if _skip(child.name) or path in exclude or path in roots:
                    continue
                info = child.stat(follow_symlinks=False)
                if info.st_dev != device:
                    continue
                check_identity(info, denied)
                if stat.S_ISDIR(info.st_mode):
                    with owned_fd(os.open(
                        child.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY,
                        dir_fd=directory,
                    )) as sub:
                        if not os.path.samestat(info, os.fstat(sub)):
                            raise wire.ProtocolError("VM input directory changed")
                        visit(path, sub, device, depth + 1)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    data = _read_file(os.open(
                        child.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=directory,
                    ), info, remaining)
                    emit(path, info, data)

    for root, fd in roots.items():
        info = os.fstat(fd)
        check_identity(info, denied)
        if stat.S_ISREG(info.st_mode):
            count()
            emit(root, info, _read_file(os.dup(fd), info, remaining))
        else:
            inventory = projects.slots.get(root)
            if inventory is not None:
                emit(root / "checklist.json", *inventory)
            visit(root, fd, info.st_dev, 0)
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
            or parts[0].casefold() in wire.HOST_FILES):
        raise wire.ProtocolError("refused unsafe VM report path")
    return path


def _name_key(path: Path) -> str:
    return unicodedata.normalize("NFD", str(path)).casefold()


class Result:
    """Treat even root in the guest as hostile. No archive extraction on the host."""

    def __init__(self, *, allow_reports: bool, project_output: bool = False) -> None:
        self.allow_reports = allow_reports
        self.project_output = project_output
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
            if self.project_output and path.parts[0].casefold() in wire.INVENTORY_FILES:
                raise wire.ProtocolError("refused VM project inventory write")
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
