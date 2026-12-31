"""Read-only Firecracker host inventory. Never run a binary or open KVM."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from core.config.agent_vm import AgentVM, _check_parents
from core.source.streams import owned_fd

_SYSTEM_DIRS = (Path("/usr/bin"), Path("/usr/local/bin"))
_KVM = Path("/dev/kvm")
_ELF_MACHINE = {"x86_64": 62, "aarch64": 183}


def _device() -> str:
    try:
        if stat.S_ISCHR(_KVM.lstat().st_mode) and os.access(_KVM, os.R_OK | os.W_OK):
            return "accessible"
    except FileNotFoundError:
        return "missing"
    except OSError:
        pass
    return "blocked"


def _binary(name: str, arch: str) -> str:
    """Screen candidate files without consulting PATH, following links or executing them."""
    for directory in _SYSTEM_DIRS:
        path = directory / name
        try:
            if any(parent.is_symlink() for parent in reversed(path.parents)):
                return "blocked"
            before = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return "blocked"
        try:
            _check_parents(path)
            if (not stat.S_ISREG(before.st_mode) or before.st_uid not in (0, os.geteuid())
                    or before.st_mode & (stat.S_ISUID | stat.S_ISGID | 0o022)
                    or not os.access(path, os.R_OK | os.X_OK)):
                return "blocked"
            with owned_fd(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)) as fd:
                info = os.fstat(fd)
                if not os.path.samestat(before, info) or before.st_ctime_ns != info.st_ctime_ns:
                    return "blocked"
                header = os.read(fd, 64)
                if (len(header) != 64 or header[:7] != b"\x7fELF\x02\x01\x01"
                        or int.from_bytes(header[16:18], "little") not in (2, 3)
                        or int.from_bytes(header[18:20], "little") != _ELF_MACHINE[arch]
                        or os.fstat(fd).st_ctime_ns != info.st_ctime_ns):
                    return "blocked"
                return "header_matches"
        except (OSError, ValueError):
            return "blocked"
    return "missing"


def prerequisites() -> tuple[str | None, dict[str, str], list[str]]:
    checks = dict.fromkeys(("platform", "kvm_device", "firecracker", "jailer"), "skipped")
    try:
        arch, _, accelerator = AgentVM.host_platform()
        if accelerator != "kvm" or arch not in _ELF_MACHINE:
            raise ValueError
    except (ValueError, OSError):
        checks["platform"] = "blocked"
        return None, checks, ["Local Firecracker requires native x86-64 or arm64 Linux with KVM."]
    checks["platform"] = "passed"
    checks["kvm_device"] = _device()
    hints = []
    if checks["kvm_device"] != "accessible":
        hints.append("KVM device presence and read/write access need verification on a disposable host.")
    for name in ("firecracker", "jailer"):
        checks[name] = _binary(name, arch)
        if checks[name] != "header_matches":
            hints.append(f"Check the system {name} executable, permissions and architecture.")
    return arch, checks, hints
