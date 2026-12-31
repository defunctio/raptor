"""Operator-owned VM image and system hypervisor discovery."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from core.config import agent_vm_trust

BACKEND = "RAPTOR_CC_VM_BACKEND"
PLACEMENT = "RAPTOR_CC_VM_PLACEMENT"


class PlacementError(ValueError):
    """Placement was refused before evaluating any local backend."""


def requested_placement() -> str:
    """Never interpret a setting as a worker address or echo arbitrary text."""
    choice = os.environ.get(PLACEMENT, "local")
    return choice if choice in ("local", "remote") else "invalid"


def requested_backend() -> str:
    """Return a fixed public label. Only an absent setting gets the default."""
    choice = os.environ.get(BACKEND, "qemu")
    return choice if choice in ("qemu", "firecracker") else "invalid"


def check_local_qemu() -> None:
    """The only admitted combination is a local QEMU guest."""
    placement = requested_placement()
    if placement == "remote":
        raise PlacementError("Remote placement is unavailable. VM dispatch is blocked.")
    if placement != "local":
        raise PlacementError("Unsupported RAPTOR_CC_VM_PLACEMENT. VM dispatch is blocked.")
    backend = requested_backend()
    if backend == "firecracker":
        raise ValueError("Firecracker supports prerequisite checks only. VM dispatch is blocked.")
    if backend != "qemu":
        raise ValueError("Unsupported RAPTOR_CC_VM_BACKEND. VM dispatch is blocked.")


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
    seal: agent_vm_trust.ImageSeal | None = field(default=None, repr=False)
    revision: str | None = None

    def check_seal(self) -> None:
        if self.seal is not None:
            self.seal.check()

    @staticmethod
    def host_platform() -> tuple[str, str, str]:
        """Return only the supported native architecture, machine and accelerator."""
        host = sys.platform
        arch = platform.machine().lower()
        if host not in {"linux", "darwin"} or arch not in {"x86_64", "arm64", "aarch64"}:
            raise ValueError("agent VMs require x86-64 or arm64 Linux or macOS")
        arch = "aarch64" if arch == "arm64" else arch
        machine = "virt" if arch == "aarch64" else "q35"
        accelerator = "hvf" if host == "darwin" else "kvm"
        return arch, machine, accelerator

    @staticmethod
    def check_accelerator(accelerator: str) -> None:
        if accelerator == "kvm" and not os.access("/dev/kvm", os.R_OK | os.W_OK):
            raise ValueError("agent VMs require access to /dev/kvm")

    @staticmethod
    def advertises_accelerator(tool: Path, requested: str) -> bool:
        """Use only an admitted executable. This checks capabilities, not boot."""
        def read(*args: str) -> list[bytes]:
            return subprocess.check_output(
                args, cwd="/", stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C"},
                timeout=10,
            ).split()

        if requested == "hvf" and read("/usr/sbin/sysctl", "-n", "kern.hv_support") != [b"1"]:
            return False
        return requested.encode("ascii") in read(str(tool), "-no-user-config", "-accel", "help")

    @staticmethod
    def system_qemu(arch: str) -> Path:
        if arch not in {"x86_64", "aarch64"}:
            raise ValueError("unsupported agent VM architecture")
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
        if sys.platform == "linux":
            from core.sandbox.agent_vm.supervise import unprivileged_binary

            if not unprivileged_binary(str(qemu)):
                raise ValueError("agent VM requires unprivileged QEMU with readable file attributes")
        return qemu

    @classmethod
    def host_hypervisor(cls) -> tuple[Path, str, str]:
        """Resolve the native hypervisor independently of the guest image."""
        arch, machine, accelerator = cls.host_platform()
        cls.check_accelerator(accelerator)
        return cls.system_qemu(arch), machine, accelerator

    @staticmethod
    def image_files() -> tuple[Path, Path]:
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
        return kernel, initrd

    @staticmethod
    def image_protocol(directory: Path, machine: str) -> bool:
        return AgentVM.image_revision(directory, machine) is not None

    @staticmethod
    def image_revision(directory: Path, machine: str) -> str | None:
        """Check the builder declaration when present. Always handshake at boot."""
        from core.sandbox.agent_vm.protocol import VERSION

        path = directory / "agent-vm.json"
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None  # Older builds can only be checked by handshake.
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                or info.st_mode & 0o022 or info.st_nlink != 1 or not 0 < info.st_size <= 4096):
            raise ValueError("unsafe agent VM declaration")
        try:
            with path.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError
            doc = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ValueError("invalid agent VM declaration") from None
        arch = {"virt": "aarch64", "q35": "x86_64"}[machine]
        if (not isinstance(doc, dict) or type(doc.get("schema")) is not int
                or doc.get("schema") != 1 or doc.get("architecture") != arch
                or doc.get("protocol") != VERSION.decode("ascii")
                or not isinstance(doc.get("revision"), str)
                or not re.fullmatch("[a-f0-9]{40}", doc["revision"])):
            raise ValueError("agent VM declaration incompatible with this host or protocol")
        return str(doc["revision"])

    @classmethod
    def discover(cls, *, deadline: float | None = None) -> AgentVM:
        check_local_qemu()
        qemu, machine, accelerator = cls.host_hypervisor()
        kernel, initrd = cls.image_files()
        revision = cls.image_revision(kernel.parent, machine)
        seal = agent_vm_trust.verify(kernel.parent, machine, deadline=deadline)
        return cls(qemu, kernel, initrd, machine, accelerator, seal, seal.revision if seal else revision)
