"""Bind a production VM build to an operator-managed OpenSSH trust root."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from subprocess import TimeoutExpired

POLICY = "RAPTOR_CC_VM_TRUSTED_SIGNERS"
MANIFEST = "agent-vm.manifest.json"
SIGNATURE = MANIFEST + ".sig"
NAMESPACE = "raptor-agent-vm-v1"
PRINCIPAL = "raptor-agent-vm"
VERIFIER = "/usr/bin/ssh-keygen"
MIB = 1 << 20
Fingerprint = tuple[int, ...]


class VerificationDeadline(TimeoutError):
    """The caller's budget expired during verification."""


def _remaining(deadline: float) -> float:
    from core.sandbox.agent_vm.protocol import remaining

    try:
        return remaining(deadline)
    except TimeoutError as exc:
        raise VerificationDeadline from exc


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid signed agent VM image")


def _identity(info: os.stat_result) -> Fingerprint:
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid in (0, os.geteuid())
             and not info.st_mode & 0o022 and info.st_size > 0)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class ImageSeal:
    """Detect replacement or revocation between admission, boot and first input."""

    files: tuple[tuple[Path, Fingerprint], ...]
    revision: str | None = None
    manifest_sha256: str | None = None

    def check(self) -> None:
        for path, expected in self.files:
            _require(_identity(path.lstat()) == expected)


def _read(path: Path, limit: int, seen: dict[Path, Fingerprint], *, digest: bool = False,
          deadline: float | None = None) -> bytes:
    identity = _identity(path.lstat())
    _require(identity[2] <= limit)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        _require(_identity(os.fstat(fd)) == identity)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            if digest:
                checksum = hashlib.sha256()
                while True:
                    if deadline is not None:
                        _remaining(deadline)
                    chunk = stream.read(MIB)
                    if not chunk:
                        break
                    checksum.update(chunk)
                result = checksum.digest()
            else:
                result = stream.read(limit + 1)
                _require(len(result) == identity[2])
        _require(_identity(os.fstat(fd)) == identity)
    finally:
        os.close(fd)
    seen[path] = identity
    return result


def _unique(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _document(data: bytes) -> dict:
    record = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    _require(isinstance(record, dict) and type(record.get("schema")) is int and record["schema"] == 1)
    return record


def manifest(image: Path, machine: str, seen: dict[Path, Fingerprint], *,
             deadline: float | None = None) -> bytes:
    """Reconstruct the only accepted signed statement from local production artifacts."""
    from core.sandbox.agent_vm.protocol import VERSION

    arch = {"q35": "x86_64", "virt": "aarch64"}.get(machine)
    _require(arch is not None)
    try:
        (image / "probe-only").lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError("probe images cannot be signed")
    declaration = _read(image / "agent-vm.json", 4096, seen)
    build = _document(declaration)
    _require(build.keys() == {"schema", "protocol", "architecture", "revision"}
             and build["architecture"] == arch and build["protocol"] == VERSION.decode("ascii")
             and isinstance(build["revision"], str) and re.fullmatch("[a-f0-9]{40}", build["revision"]) is not None)
    inventory = _read(image / "toolkit-inventory.json", MIB, seen)
    tools = _document(inventory)
    _require(tools.get("architecture") == arch)
    for key in ("recipe_sha256", "uv_lock_sha256", "cli_sha256"):
        _require(isinstance(tools.get(key), str) and re.fullmatch("[a-f0-9]{64}", tools[key]) is not None)
    for key in ("packages", "debian", "python", "helpers", "skills"):
        _require(isinstance(tools.get(key), dict))
    _require(bool(tools["packages"] and tools["python"])
             and all(isinstance(version, str) and tools["debian"].get(package) == version
                     for package, version in tools["packages"].items()))
    data = {
        **build,
        "sha256": {
            "vmlinuz": _read(image / "vmlinuz", 256 * MIB, seen, digest=True, deadline=deadline).hex(),
            "initramfs.cpio.gz": _read(image / "initramfs.cpio.gz", 3072 * MIB, seen,
                                       digest=True, deadline=deadline).hex(),
            "agent-vm.json": hashlib.sha256(declaration).hexdigest(),
            "toolkit-inventory.json": hashlib.sha256(inventory).hexdigest(),
        },
        "toolkit": tools,
    }
    encoded = (json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
    _require(len(encoded) <= 2 * MIB)
    return encoded


def verify(image: Path, machine: str, *, deadline: float | None = None) -> ImageSeal | None:
    """Unset policy admits legacy unsigned builds only. Never ignore a partial configuration."""
    from core.config.agent_vm import _check_parents

    configured = os.environ.get(POLICY)
    budget = None
    try:
        if configured is None:
            for file in (MANIFEST, SIGNATURE):
                try:
                    (image / file).lstat()
                except FileNotFoundError:
                    continue
                raise ValueError
            return None
        signers = Path(configured)
        _require(signers.is_absolute() and signers.resolve(strict=True) == signers
                 and not signers.is_relative_to(image))
        _check_parents(signers)
        seen: dict[Path, Fingerprint] = {}
        keys = _read(signers, 64 * 1024, seen).decode("ascii").splitlines()
        # A dedicated list of direct public keys only. No wildcards, key
        # authorities, includes or principal selection by the image.
        _require(bool(keys) and all(re.fullmatch(
            PRINCIPAL + r" ssh-ed25519 [A-Za-z0-9+/]+=*", key,
        ) is not None for key in keys))
        signature = image / SIGNATURE
        _read(signature, 16 * 1024, seen)
        signed = _read(image / MANIFEST, 2 * MIB, seen)
        budget = _remaining(deadline) if deadline is not None else None
        subprocess.run(
            [VERIFIER, "-Y", "verify", "-f", str(signers), "-I", PRINCIPAL,
             "-n", NAMESPACE, "-s", str(signature)],
            input=signed, check=True, timeout=min(10, budget) if budget is not None else 10,
            cwd="/", close_fds=True,
            env={"HOME": "/nonexistent", "PATH": "/usr/bin:/bin", "LANG": "C"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        _require(manifest(image, machine, seen, deadline=deadline) == signed)
        seal = ImageSeal(tuple(seen.items()), _document(signed)["revision"], hashlib.sha256(signed).hexdigest())
        seal.check()
        return seal
    except TimeoutExpired:
        if budget is not None and budget <= 10:
            raise VerificationDeadline from None
        raise ValueError("agent VM signature or signed image verification failed") from None
    except VerificationDeadline:
        raise
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise ValueError("agent VM signature or signed image verification failed") from None
