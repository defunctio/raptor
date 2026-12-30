"""Operator-owned VM image and system hypervisor discovery."""

from __future__ import annotations

import os
import platform
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path


def _check_parents(path: Path, *, hypervisor: bool = False) -> None:
    """Prevent substitution between admission and QEMU opening its files."""
    for parent in path.parents:
        info = parent.stat()
        if info.st_uid not in (0, os.geteuid()):
            raise ValueError("untrusted agent VM runtime directory owner")
        if not info.st_mode & 0o022:
            continue
        # A root-owned sticky directory such as /tmp protects the next
        # component, whose owner and mode are checked separately.
        if info.st_uid == 0 and info.st_mode & stat.S_ISVTX:
            continue
        # Homebrew can use an admin-writable prefix. Limit the exception
        # to the system tool, never the operator's private image tree.
        if hypervisor and sys.platform == "darwin" and not info.st_mode & 0o002:
            import grp
            try:
                if grp.getgrgid(info.st_gid).gr_name == "admin":
                    continue
            except KeyError:
                raise ValueError("unknown agent VM runtime group") from None
        raise ValueError("unsafe agent VM runtime directory permissions")


@dataclass(frozen=True)
class AgentVM:
    qemu: Path
    kernel: Path
    initrd: Path
    machine: str
    accelerator: str

    @staticmethod
    def host_hypervisor() -> tuple[Path, str, str]:
        """Resolve the native hypervisor independently of the guest image."""
        host = sys.platform
        arch = platform.machine().lower()
        if host not in {"linux", "darwin"} or arch not in {"x86_64", "arm64", "aarch64"}:
            raise ValueError("agent VMs require x86-64 or arm64 Linux or macOS")
        arch = "aarch64" if arch == "arm64" else arch
        machine = "virt" if arch == "aarch64" else "q35"
        accelerator = "hvf" if host == "darwin" else "kvm"
        if accelerator == "kvm" and not os.access("/dev/kvm", os.R_OK | os.W_OK):
            raise ValueError("agent VMs require access to /dev/kvm")
        # No PATH lookup in a potentially target-influenced working directory.
        tool = shutil.which(f"qemu-system-{arch}", path="/usr/bin:/usr/local/bin:/opt/homebrew/bin")
        if not tool:
            raise ValueError(f"install qemu-system-{arch} for agent VMs")
        # Package managers commonly install a symlink. Check its final
        # target and execute that same absolute path without a PATH search.
        qemu = Path(tool).resolve(strict=True)
        _check_parents(qemu, hypervisor=True)
        info = qemu.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                or info.st_mode & (0o022 | stat.S_ISUID | stat.S_ISGID)
                or not os.access(qemu, os.X_OK) or not info.st_size):
            raise ValueError("unsafe agent VM hypervisor ownership, permissions or file type")
        return qemu, machine, accelerator

    @classmethod
    def discover(cls) -> AgentVM:
        qemu, machine, accelerator = cls.host_hypervisor()
        image = Path(os.environ.get("RAPTOR_CC_VM_DIR") or Path.home() / ".config/raptor/agent-vm")
        if not image.is_absolute() or ".." in image.parts or image.is_symlink():
            raise ValueError("RAPTOR_CC_VM_DIR must be an absolute image directory")
        image = image.resolve(strict=True)
        _check_parents(image)
        if (image / "probe-only").exists():
            raise ValueError("a test probe cannot run agent delegations")
        kernel = image / "vmlinuz"
        initrd = image / "initramfs.cpio.gz"
        for path in (image, kernel, initrd):
            info = path.lstat()
            if (info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022
                    or not (stat.S_ISDIR if path == image else stat.S_ISREG)(info.st_mode)
                    or (path != image and (info.st_nlink != 1 or info.st_size == 0))
                    or not os.access(path, os.R_OK)):
                raise ValueError("unsafe agent VM image ownership, permissions or file type")
        return cls(qemu, kernel, initrd, machine, accelerator)
