"""Private recipe selection and inventory, without package installation or boot."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from core.testing.module_bindings import patch_module_attribute
from vm.agent import toolkit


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
    "symlink", "directory", "hardlink", "manifest", "writable", "shared", "fifo",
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


@pytest.mark.parametrize("state", ["present", "install", "mismatch"])
def test_package_pins_are_enforced_and_verified(monkeypatch, state):
    pins = {"python3": "3.13.5-1", "ripgrep": "14.1.1-1+b4"}
    calls = []
    results = iter([pins if state == "present" else {}, {} if state == "mismatch" else pins])
    monkeypatch.setattr(toolkit, "_debian", lambda: next(results))

    def fake(command, *, check):
        assert check
        calls.append(command)

    patch_module_attribute(monkeypatch, toolkit, "subprocess", "run", fake)
    if state == "mismatch":
        with pytest.raises(ValueError):
            toolkit._dependencies(pins)
    else:
        assert toolkit._dependencies(pins) == pins
    if state == "present":
        assert not calls
    else:
        assert calls == [
            ["/usr/bin/apt-get", "update"],
            ["/usr/bin/apt-get", "install", "-y", "--no-remove", "--no-install-recommends",
             "python3=3.13.5-1", "ripgrep=14.1.1-1+b4"],
        ]
