"""Private recipe selection and inventory, without package installation or boot."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from core.testing.module_bindings import patch_module_attribute
from vm.agent import toolkit

AGENT = Path(toolkit.__file__).parent


@pytest.fixture
def recipe(tmp_path):
    root = tmp_path / "recipe"
    toolkit.example(root)
    return root


def _write(root, value):
    (root / "manifest.json").write_text(json.dumps(value))


def _load(root):
    return json.loads((root / "manifest.json").read_bytes())


def _helper(root):
    manifest = _load(root)
    pins = {}
    for arch, machine in toolkit.MACHINES.items():
        folder = root / "helpers" / arch
        folder.mkdir(parents=True)
        # A header only. No runnable binaries are needed in the test suite.
        data = b"\x7fELF\x02\x01" + bytes(12) + machine.to_bytes(2, "little") + bytes(44)
        (folder / "fixture").write_bytes(data)
        pins[arch] = hashlib.sha256(data).hexdigest()
    manifest["helpers"]["fixture"] = pins
    _write(root, manifest)


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_only_pinned_files_for_requested_architecture_enter_context(recipe, tmp_path, arch):
    _helper(recipe)
    manifest = _load(recipe)
    manifest["packages"]["optional"] = {"x86_64": "1:2-3+b4", "aarch64": "2-3~rc1"}
    _write(recipe, manifest)
    (recipe / "skills/greeting/other.md").write_text("ignored")
    (recipe / "unselected").write_text("ignored")
    dest = tmp_path / "context"
    toolkit.stage(recipe, dest, arch)
    assert {str(f.relative_to(dest)) for f in dest.rglob("*") if f.is_file()} == {
        "manifest.json", "bin/fixture", "skills/greeting/SKILL.md", "skills/tally/SKILL.md",
    }
    assert (dest / "bin/fixture").read_bytes() == (recipe / "helpers" / arch / "fixture").read_bytes()
    assert (dest / "bin/fixture").stat().st_mode & 0o7777 == 0o755
    assert (dest / "skills/tally/SKILL.md").stat().st_mode & 0o7777 == 0o644
    info = toolkit._recipe((dest / "manifest.json").read_bytes(), arch)
    assert info["architecture"] == arch
    assert info["packages"]["optional"] == manifest["packages"]["optional"][arch]
    assert info["recipe_sha256"] == toolkit._recipe((recipe / "manifest.json").read_bytes(), arch)["recipe_sha256"]
    with pytest.raises(FileExistsError):
        toolkit.stage(recipe, dest, arch)


@pytest.mark.parametrize("problem", [
    "version", "boolean", "extra", "duplicate", "missing", "arm-pin", "package", "option",
    "skill", "skill-file", "case", "entry", "digest", "wrong-type", "helper", "count",
])
def test_invalid_recipes_are_refused_before_copy(recipe, tmp_path, problem):
    manifest = _load(recipe)
    files = manifest["skills"]["greeting"]
    digest = files["SKILL.md"]
    pins = manifest["packages"]["python3"]
    if problem == "version":
        manifest["schema"] = 2
    elif problem == "boolean":
        manifest["schema"] = True
    elif problem == "extra":
        manifest["additional"] = []
    elif problem == "missing":
        del manifest["packages"]["ripgrep"]
    elif problem == "arm-pin":
        del pins["aarch64"]
    elif problem == "package":
        manifest["packages"]["-invalid"] = pins
    elif problem == "option":
        pins["x86_64"] = "1.0 --option"
    elif problem == "skill":
        manifest["skills"]["../outside"] = files
    elif problem == "skill-file":
        files["../other.md"] = digest
    elif problem == "case":
        files["skill.md"] = digest
    elif problem == "entry":
        files["readme.txt"] = files.pop("SKILL.md")
    elif problem == "digest":
        files["SKILL.md"] = "a" * 63
    elif problem == "wrong-type":
        manifest["skills"] = []
    elif problem == "helper":
        manifest["helpers"]["/absolute"] = dict.fromkeys(toolkit.MACHINES, digest)
    elif problem == "count":
        manifest["skills"] = {f"skill{i}": files for i in range(65)}
    _write(recipe, manifest)
    if problem == "duplicate":
        (recipe / "manifest.json").write_text('{"schema":1,' + json.dumps(manifest)[1:])
    dest = tmp_path / "context"
    with pytest.raises(ValueError):
        toolkit.stage(recipe, dest, "x86_64")
    assert not dest.exists()


@pytest.mark.parametrize("problem", [
    "symlink", "directory", "hardlink", "manifest", "writable", "shared", "group-manifest", "fifo",
    "digest", "large", "wrong-cpu", "short", "utf8", "nul", "relative",
])
def test_refuse_untrusted_or_unverified_material(recipe, tmp_path, problem):
    file = recipe / "skills/tally/SKILL.md"
    other = tmp_path / "other"
    if problem in ("symlink", "directory", "manifest"):
        source = {"symlink": file, "directory": file.parent, "manifest": recipe / "manifest.json"}[problem]
        source.rename(other)
        source.symlink_to(other)
    elif problem == "hardlink":
        other.hardlink_to(file)
    elif problem == "writable":
        file.chmod(0o666)
    elif problem == "shared":
        recipe.chmod(0o777)
    elif problem == "group-manifest":
        (recipe / "manifest.json").chmod(0o664)
    elif problem == "fifo":
        file.rename(other)
        os.mkfifo(file)
    elif problem == "digest":
        file.write_text("changed")
    elif problem in ("wrong-cpu", "short"):
        _helper(recipe)
        elf = recipe / "helpers/x86_64/fixture"
        elf.write_bytes((recipe / "helpers/aarch64/fixture").read_bytes() if problem == "wrong-cpu" else b"x")
        manifest = _load(recipe)
        manifest["helpers"]["fixture"]["x86_64"] = hashlib.sha256(elf.read_bytes()).hexdigest()
        _write(recipe, manifest)
    elif problem == "relative":
        recipe = Path("relative")
    else:
        data = {"large": bytes(toolkit.MIB + 1), "utf8": b"\xff", "nul": b"a\0b"}[problem]
        file.write_bytes(data)
        manifest = _load(recipe)
        manifest["skills"]["tally"]["SKILL.md"] = hashlib.sha256(data).hexdigest()
        _write(recipe, manifest)
    with pytest.raises((OSError, ValueError)):
        toolkit.stage(recipe, tmp_path / "context", "x86_64")


def test_build_stages_private_recipe_even_when_tar_preserves_permissions(tmp_path):
    # Use a tiny disposable tree and the real build script up to the Docker boundary.
    root = tmp_path / "repo"
    agent = root / "vm/agent"
    agent.mkdir(parents=True)
    for name in ("build", "toolkit.py", "probe"):
        shutil.copyfile(AGENT / name, agent / name)
    shutil.copytree(AGENT / "toolkit", agent / "toolkit")
    for file in ("packages/file", "libexec/file", ".claude/skills/file", "pyproject.toml", "uv.lock",
                 "core/sandbox/agent_vm/protocol.py"):
        (root / file).parent.mkdir(parents=True, exist_ok=True)
        (root / file).write_text("PROBE_VERSION = b'fixture'\n")
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
           "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q", "--template="], cwd=root, env=env, check=True)
    subprocess.run(["git", "add", "."], cwd=root, env=env, check=True)
    # Resolve a tree without a commit. Override permissive Git defaults in the
    # fixture and force tar to preserve archive modes as root would.
    harness = """
    git() {
        if [ "$1" = rev-parse ]; then command git write-tree
        else command git -c tar.umask=0000 "$@"; fi
    }
    tar() { command tar -p "$@"; }
    docker() {
        for context do :; done
        cp -pR "$context/vm/agent/toolkit" "$HOME/extracted"
        cat "$context/toolkit-packages"
        exit 42
    }
    . "$0"
    """
    result = subprocess.run(
        ["/bin/sh", "-c", harness, str(agent / "build"), "--probe", str(tmp_path / "image")],
        cwd=root, env=env, stdout=subprocess.PIPE, text=True, timeout=30,
    )
    assert result.returncode == 42
    extracted = tmp_path / "extracted"
    assert extracted.stat().st_mode & 0o777 == 0o700
    assert (extracted / "manifest.json").stat().st_mode & 0o777 == 0o600
    assert any(arg.startswith("python3=") for arg in result.stdout.splitlines())
    assert any(arg.startswith("ripgrep=") for arg in result.stdout.splitlines())


@pytest.mark.parametrize("preinstalled", [False, True])
def test_initial_install_uses_pins_and_refuses_downgrades(tmp_path, preinstalled):
    pins = {"python3": "3.13.5-1", "ripgrep": "1", "mount": "2:2-1"}
    args = toolkit._builder_packages(pins)
    (tmp_path / "toolkit-packages").write_text("\n".join(args) + "\n")
    dockerfile = (AGENT / "Dockerfile").read_text()
    assert dockerfile.count("apt-get install") == 1
    install = dockerfile.split("RUN <<'PACKAGES'\n", 1)[1].split("\nPACKAGES\n", 1)[0]
    # Simulate two available versions, with 2 the current default. Only the
    # fake APT is available to this isolated builder step.
    fake = """
    apt-get() {
        if [ "$1" = update ]; then return 0; fi
        printf '%s\\n' "$@"
        version=2
        for arg do
            case "$arg" in
                ripgrep=1) version=1 ;;
                APT::Get::allow-downgrades=false) forbid=1 ;;
            esac
        done
        if [ "$NEWER" = 1 ] && [ "$version" = 1 ] && [ "$forbid" = 1 ]; then return 100; fi
    }
    """
    result = subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", fake + install], cwd=tmp_path,
        env={"PATH": str(tmp_path), "NEWER": str(int(preinstalled))}, stdout=subprocess.PIPE, text=True,
    )
    assert result.returncode == (100 if preinstalled else 0)
    assert result.stdout.splitlines() == [
        "install", "-y", "--no-remove", "--no-install-recommends", "-o", "APT::Get::allow-downgrades=false",
        "ca-certificates", "cpio", "gzip", "iproute2", "mount=2:2-1", "python3=3.13.5-1",
        "python3-venv=3.13.5-1", "ripgrep=1",
    ]


@pytest.mark.parametrize("actual", ["1", "2", None])
def test_inventory_checks_installed_versions_without_a_second_install(monkeypatch, actual):
    packages = {"ripgrep": actual} if actual else {}
    monkeypatch.setattr(toolkit, "_debian", lambda: packages)
    patch_module_attribute(monkeypatch, toolkit, "subprocess", "run", lambda *a, **kw: pytest.fail("late install"))
    if actual == "1":
        assert toolkit._dependencies({"ripgrep": "1"}) == packages
    else:
        with pytest.raises(ValueError, match="toolkit pins"):
            toolkit._dependencies({"ripgrep": "1"})
