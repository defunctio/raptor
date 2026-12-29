"""Guest-only init helper. Run one unprivileged CLI in a RAM filesystem."""

from __future__ import annotations

import ctypes
import json
import os
import resource
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import time
from pathlib import Path

from . import protocol as wire

_UID = 1000
_HOME = Path("/run/agent-home")
_WORK = Path("/run/work")


def _send(fd: int, tag: bytes, data: bytes = b"") -> None:
    packet = memoryview(wire.frame(tag, data))
    while packet:
        packet = packet[os.write(fd, packet):]


def _read(fd: int, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        block = os.read(fd, min(size - len(data), wire.CHUNK))
        if not block:
            raise wire.ProtocolError("VM channel closed")
        data.extend(block)
    return bytes(data)


def _expect(fd: int, tag: bytes, limit: int = 0) -> bytes:
    actual, channel, size = wire.HEADER.unpack(_read(fd, wire.HEADER.size))
    if actual != tag or channel or size > limit:
        raise wire.ProtocolError("unexpected setup message")
    return _read(fd, size)


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700)
    os.chown(path, _UID, _UID)


def _withhold_run_record(output: Path) -> None:
    """Give helpers the same lifecycle signal as run_record_withheld().

    Both files are guest-local. /dev/shm is a separate tmpfs mounted by
    init. The empty, read-only mount cannot be unlinked by the output owner.
    """
    source = Path("/dev/shm/agent-run-record")
    record = output / wire.RUN_RECORD
    source.touch(mode=0o444, exist_ok=False)
    record.touch(mode=0o444, exist_ok=False)
    mount = ctypes.CDLL(None).mount
    bind, remount, readonly = 4096, 32, 1  # Linux MS_BIND, MS_REMOUNT, MS_RDONLY
    target = os.fsencode(record)
    if (mount(os.fsencode(source), target, None, bind, None)
            or mount(None, target, None, bind | remount | readonly, None)
            or record.stat().st_dev == output.stat().st_dev
            or not os.statvfs(record).f_flag & os.ST_RDONLY):
        raise wire.ProtocolError("cannot withhold the guest run record")


def _stage(fd: int, job: dict) -> set[Path]:
    """Recreate approved paths so absolute paths in staged JSON still work."""
    roots = [Path(p) for p in job["roots"]]
    file_target = Path(job["file_target"]) if job["file_target"] else None
    for root in sorted(roots, key=lambda p: len(p.parts)):
        if (not root.is_absolute() or ".." in root.parts
                or root.resolve() != root or root.exists()
                or root.parts[1] in ("dev", "sys", "proc", "etc", "usr", "run", "boot")
                or root.is_relative_to(wire.RAPTOR) or root.is_relative_to(_HOME)):
            raise wire.ProtocolError("input conflicts with guest image")
        if root == file_target:
            root.parent.mkdir(parents=True, exist_ok=True)
        else:
            root.mkdir(parents=True)
    output = Path(job["output"]) if job["output"] else None
    staged = set()
    while True:
        header = _expect(fd, b"F", wire.MTIME.size + 4096)
        if not header:
            break
        if len(header) <= wire.MTIME.size:
            raise wire.ProtocolError("incomplete snapshot header")
        mtime, = wire.MTIME.unpack_from(header)
        path = Path(os.fsdecode(header[wire.MTIME.size:]))
        if ".." in path.parts or not any(path.is_relative_to(r) for r in roots):
            raise wire.ProtocolError("invalid snapshot path")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(_expect(fd, b"B", wire.MAX_FILE))
            file.flush()
            os.utime(file.fileno(), ns=(mtime, mtime))
        if output and path.is_relative_to(output):
            staged.add(path)
    if output:
        if job["project_output"]:
            # A first project run may rebuild an absent checklist. Neither
            # that copy nor a newly sharded layout is a publishable report.
            staged.update(output / name for name in wire.INVENTORY_FILES)
        _withhold_run_record(output)
        os.chown(output, _UID, _UID)
    if job["system_prompt"]:
        system = Path(wire.PROMPT)
        system.write_text(job["system_prompt"], encoding="utf-8")
        system.chmod(0o600)
        os.chown(system, _UID, _UID)
    return staged


def _export(fd: int, root: Path, staged: set[Path]) -> None:
    """Return new ordinary reports only. The host independently enforces policy."""
    for base, dirs, files, parent in os.fwalk(root, follow_symlinks=False):
        top = Path(base) == root
        dirs[:] = [d for d in dirs if not d.startswith(".") and Path(base) / d not in staged
                   and not (top and d.casefold() in wire.HOST_FILES)]
        for name in files:
            path = Path(base) / name
            if (path in staged or name.startswith(".") or path.suffix not in wire.REPORT_SUFFIXES
                    or (top and name.casefold() in wire.HOST_FILES)):
                continue
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                continue
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                   dir_fd=parent), "rb") as src:
                info = os.fstat(src.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise wire.ProtocolError("invalid report")
                _send(fd, b"F", os.fsencode(path.relative_to(root)))
                while data := src.read(wire.CHUNK):
                    _send(fd, b"B", data)
                _send(fd, b"B")


def _run(fd: int, job: dict) -> None:
    # PID 1 must explicitly handle the signal. Bound orphan lifetime even
    # if the host process is killed while the channel is idle.
    signal.alarm(int(job["timeout"]) + 30)
    _private_dir(_HOME)
    _private_dir(_WORK)
    staged = _stage(fd, job)
    # Never inherit init's environment, supplementary groups, or port.
    env = {
        **job["env"], "HOME": str(_HOME), "USER": "agent", "LOGNAME": "agent",
        "PATH": "/opt/raptor/.venv/bin:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
        "TMPDIR": "/tmp", "RAPTOR_NONINTERACTIVE": "1",
    }
    with socket.socket() as listener, tempfile.TemporaryFile() as prompt:
        listener.bind(("127.0.0.1", wire.PORT))
        listener.listen(wire.MAX_CONNECTIONS)
        prompt.write(job["prompt"].encode("utf-8"))
        prompt.seek(0)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_NPROC, (512, 512))
        resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
        # Linux PR_SET_NO_NEW_PRIVS. Guest tools cannot regain root via setuid.
        if ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) != 0:
            raise wire.ProtocolError("cannot set no_new_privs")
        _send(fd, b"A")
        _expect(fd, b"G")
        deadline = time.monotonic() + job["timeout"]
        with subprocess.Popen(
            [wire.AGENT, *job["args"]], env=env, cwd=job["output"] or _WORK,
            user=_UID, group=_UID, extra_groups=(), umask=0o077,
            stdin=prompt, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as proc:
            assert proc.stdout is not None and proc.stderr is not None
            wire.relay(fd, deadline=deadline, peer=listener,
                       streams={proc.stdout.fileno(): b"1", proc.stderr.fileno(): b"2"})
            status = proc.wait(timeout=wire.remaining(deadline))
    if status == 0 and job["output"]:
        _export(fd, Path(job["output"]), staged)
    _send(fd, b"R", struct.pack("!i", status))


def main() -> None:
    signal.signal(signal.SIGALRM, lambda *_: os._exit(1))
    signal.alarm(90)
    # No udev in the initramfs. virtio-serial enumerates the first port as 1.
    port = Path("/dev/vport0p1")
    for _ in range(300):
        if port.exists():
            break
        time.sleep(0.05)
    with port.open("r+b", buffering=0) as stream:
        fd = stream.fileno()
        try:
            if os.geteuid() or not os.access(wire.AGENT, os.X_OK):
                raise wire.ProtocolError("missing guest runtime")
            port.chmod(0o600)
            _send(fd, b"V", wire.PROBE_VERSION if Path("/probe-only").exists() else wire.VERSION)
            _run(fd, json.loads(_expect(fd, b"J", wire.MAX_JOB)))
        except Exception:
            # No exception text, paths, prompts or credentials on the console.
            _send(fd, b"X")
        # The host destroys the entire VM after reading the final record.
        # Exiting init first can truncate queued bytes on virtio-serial.
        time.sleep(30)


if __name__ == "__main__":
    main()
