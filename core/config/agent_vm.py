"""Operator-owned VM image and system hypervisor discovery."""

from __future__ import annotations

import os
import platform
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AgentVM:
    qemu: Path
    kernel: Path
    initrd: Path
    machine: str
    accelerator: str

    @classmethod
    def discover(cls) -> AgentVM:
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
        image = Path(os.environ.get("RAPTOR_CC_VM_DIR") or Path.home() / ".config/raptor/agent-vm")
        if not image.is_absolute() or ".." in image.parts or image.is_symlink():
            raise ValueError("RAPTOR_CC_VM_DIR must be an absolute image directory")
        image = image.resolve(strict=True)
        # A writable ancestor could be used to substitute both image files
        # after inspection. A root-owned sticky system temp directory is
        # safe provided the next component, like all others, is trusted.
        for parent in image.parents:
            info = parent.stat()
            sticky = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in (0, os.geteuid()) or (info.st_mode & 0o022 and not sticky):
                raise ValueError("unsafe agent VM image parent")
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
        return cls(Path(tool).resolve(), kernel.resolve(), initrd.resolve(), machine, accelerator)
