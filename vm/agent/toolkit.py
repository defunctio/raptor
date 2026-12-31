"""Stage an approved VM recipe on the host and inventory it inside the builder."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import sys
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from typing import Iterator

MACHINES = {"x86_64": 62, "aarch64": 183}
PLATFORMS = {"linux/amd64": "x86_64", "linux/arm64": "aarch64"}
ROOT = Path("/opt/raptor")
MIB = 1024 * 1024
NAME = r"[a-z][a-z0-9_-]{0,63}"
DIGEST = r"[0-9a-f]{64}"


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid VM toolkit")


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _canonical(value: dict) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@contextmanager
def _open(name: str, parent: int | None = None, *, directory: bool = True) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags | os.O_DIRECTORY if directory else flags, dir_fd=parent)
    try:
        info = os.fstat(fd)
        _require(info.st_uid in {0, os.getuid()} and not (info.st_mode & 0o022))
        if not directory:
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        yield fd
    finally:
        os.close(fd)


def _read(directory: int, name: str, limit: int) -> bytes:
    with _open(name, directory, directory=False) as fd:
        with os.fdopen(fd, "rb", closefd=False) as file:
            data = file.read(limit + 1)
    _require(0 < len(data) <= limit)
    return data


def _mapping(items: object, pattern: str) -> dict:
    if not isinstance(items, dict):
        raise ValueError("expected mapping")
    _require(len(items) <= 64 and all(re.fullmatch(pattern, key) for key in items))
    return items


def _matches(pattern: str, value: object) -> None:
    _require(isinstance(value, str) and re.fullmatch(pattern, value) is not None)


def _select(items: dict, pattern: str, arch: str) -> dict[str, str]:
    pins = {}
    for name, versions in items.items():
        _require(isinstance(versions, dict) and versions.keys() == MACHINES.keys())
        for value in versions.values():
            _matches(pattern, value)
        pins[name] = versions[arch]
    return pins


def _recipe(data: bytes, arch: str) -> dict:
    raw = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    _require(isinstance(raw, dict) and raw.keys() == {"schema", "packages", "helpers", "skills"})
    _require(type(raw["schema"]) is int and raw["schema"] == 1 and arch in MACHINES)
    packages = _mapping(raw["packages"], r"[a-z0-9][a-z0-9.+-]{1,95}")
    _require({"python3", "ripgrep"} <= packages.keys())
    skills = _mapping(raw["skills"], NAME)
    for files in skills.values():
        _mapping(files, r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}\.(?:md|txt|json)")
        _require("SKILL.md" in files and len({key.lower() for key in files}) == len(files))
        for digest in files.values():
            _matches(DIGEST, digest)
    return {
        "schema": 1, "architecture": arch, "recipe_sha256": _digest(_canonical(raw)),
        "packages": _select(packages, r"(?:[0-9]+:)?[0-9][A-Za-z0-9.+~-]{0,127}", arch),
        "helpers": _select(_mapping(raw["helpers"], NAME), DIGEST, arch),
        "skills": skills,
    }


def stage(source: Path, destination: Path, arch: str) -> dict[str, str]:
    """Stage verified files and return the selected architecture's package pins."""
    _require(source.is_absolute() and ".." not in source.parts)
    remaining = 128 * MIB

    def copy(parent: int, file: str, expected: str, target: Path, *, binary: bool) -> None:
        nonlocal remaining
        data = _read(parent, file, min(remaining, 64 * MIB if binary else MIB))
        _require(_digest(data) == expected)
        remaining -= len(data)
        if binary:
            _require(len(data) >= 64 and data.startswith(b"\x7fELF\x02\x01"))
            _require(int.from_bytes(data[18:20], "little") == MACHINES[arch])
        else:
            _require("\0" not in data.decode("utf-8"))
        with target.open("xb") as output:
            output.write(data)
        target.chmod(0o755 if binary else 0o644)

    with _open(str(source)) as root:
        manifest = _read(root, "manifest.json", MIB)
        recipe = _recipe(manifest, arch)
        destination.mkdir(mode=0o700)
        (destination / "bin").mkdir()
        (destination / "skills").mkdir()
        if recipe["helpers"]:
            with _open("helpers", root) as helpers, _open(arch, helpers) as directory:
                for name, digest in recipe["helpers"].items():
                    copy(directory, name, digest, destination / "bin" / name, binary=True)
        if recipe["skills"]:
            with _open("skills", root) as skills:
                for name, files in recipe["skills"].items():
                    target = destination / "skills" / name
                    target.mkdir()
                    with _open(name, skills) as folder:
                        for file, digest in files.items():
                            copy(folder, file, digest, target / file, binary=False)
        (destination / "manifest.json").write_bytes(_canonical(json.loads(manifest)))
    return recipe["packages"]


def _builder_packages(pins: dict[str, str]) -> list[str]:
    """One argument per line for the initial install, before Python exists."""
    # Debian's python3-venv depends on the matching python3 version.
    versions = {"python3-venv": pins["python3"], **pins}
    required = {"ca-certificates", "cpio", "gzip", "iproute2", "mount"}
    return sorted(required - versions.keys()) + [
        f"{name}={version}" for name, version in sorted(versions.items())
    ]


def _debian() -> dict[str, str]:
    packages = subprocess.check_output([
        "/usr/bin/dpkg-query", "-W", "-f=${Package}\t${Version}\t${db:Status-Status}\n",
    ], text=True)
    rows = [line.split("\t") for line in packages.splitlines()]
    return {name: version for name, version, status in rows if status == "installed"}


def _dependencies(pins: dict[str, str]) -> dict[str, str]:
    """Verify the installed versions independently before sealing the inventory."""
    packages = _debian()
    if not pins.items() <= packages.items():
        raise ValueError("Installed packages do not match the VM toolkit pins")
    return packages


def install() -> None:
    """Builder-only entry point. The image contains no runtime installer."""
    directory = ROOT / "toolkit"
    _require(Path("/image/vmlinuz").is_file() and Path("/guest/init").is_file())
    recipe = _recipe((directory / "manifest.json").read_bytes(), platform.machine())
    packages = _dependencies(recipe["packages"])
    for name, digest in recipe["helpers"].items():
        _require(_digest((directory / "bin" / name).read_bytes()) == digest)
    for name, files in recipe["skills"].items():
        for file, digest in files.items():
            _require(_digest((directory / "skills" / name / file).read_bytes()) == digest)
    libraries = [str(p) for p in (ROOT / ".venv/lib").glob("python*/site-packages")]
    _require(bool(libraries))
    python = {dist.metadata["Name"]: dist.version for dist in metadata.distributions(path=libraries)}
    _require(bool(python))
    with Path("/guest/usr/local/bin/claude").open("rb") as executable:
        cli_sha256 = hashlib.file_digest(executable, "sha256").hexdigest()
    inventory = _canonical({
        **recipe, "debian": packages, "python": python,
        "cli_sha256": cli_sha256,
        "uv_lock_sha256": _digest((ROOT / "uv.lock").read_bytes()),
    })
    (directory / "inventory.json").write_bytes(inventory)
    Path("/image/toolkit-inventory.json").write_bytes(inventory)


def example(destination: Path) -> None:
    """Write two inert fixtures into a new directory outside the checkout."""
    manifest = json.loads(Path(__file__).with_name("toolkit").joinpath("manifest.json").read_bytes())
    destination.mkdir(mode=0o700)
    for name, data in (("greeting", b"Hello\n"), ("tally", b"One two three\n")):
        folder = destination / "skills" / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_bytes(data)
        manifest["skills"][name] = {"SKILL.md": _digest(data)}
    (destination / "manifest.json").write_bytes(_canonical(manifest))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("example").add_argument("destination", type=Path)
    prepare = commands.add_parser("stage")
    prepare.add_argument("source", type=Path)
    prepare.add_argument("destination", type=Path)
    prepare.add_argument("platform", choices=sorted(PLATFORMS))
    options = parser.parse_args()
    os.umask(0o077)
    try:
        if options.command == "example":
            example(options.destination)
        else:
            pins = stage(options.source, options.destination, PLATFORMS[options.platform])
            print(*_builder_packages(pins), sep="\n")
    except (OSError, ValueError, RecursionError):
        print("Check the VM toolkit schema, pins, architecture and file permissions.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
