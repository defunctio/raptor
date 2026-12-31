"""Sign only disposable local test artifacts. No VM, account, SSH agent or network."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.config import agent_vm as config
from core.config import agent_vm_trust as trust
from core.sandbox import SandboxSetupError
from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm import runner
from vm.agent import doctor, manifest

VM = config.AgentVM


def _ssh(*args):
    subprocess.run(
        ["/usr/bin/ssh-keygen", "-q", *args], check=True, timeout=10, cwd="/",
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={"PATH": os.defpath, "HOME": "/nonexistent", "LANG": "C"},
    )


@pytest.fixture(scope="module")
def keys():
    if not Path("/usr/bin/ssh-keygen").is_file():
        pytest.skip("system OpenSSH required for signed release integration")
    with tempfile.TemporaryDirectory() as private:
        pair = [Path(private) / label for label in ("current", "next")]
        for path in pair:
            _ssh("-t", "ed25519", "-C", "offline-fixture", "-N", "", "-f", str(path))
        yield pair


def _authorize(signers, *keys):
    lines = []
    for path in keys:
        public = path.with_suffix(".pub").read_text().split()
        lines.append(" ".join([trust.PRINCIPAL, *public[:2]]))
    signers.write_text("\n".join(lines) + "\n")
    signers.chmod(0o600)


def _release(root, revision, key, *, namespace=trust.NAMESPACE, arch="x86_64"):
    root.mkdir(mode=0o700)
    (root / "vmlinuz").write_bytes(b"fixture kernel")
    (root / "initramfs.cpio.gz").write_bytes(b"fixture initrd")
    (root / "agent-vm.json").write_text(json.dumps({
        "schema": 1, "revision": revision * 40, "protocol": wire.VERSION.decode(), "architecture": arch,
    }))
    (root / "toolkit-inventory.json").write_text(json.dumps({
        "schema": 1, "architecture": arch, "recipe_sha256": "a" * 64, "uv_lock_sha256": "b" * 64,
        "cli_sha256": "c" * 64, "debian": {"python3": "3"}, "packages": {"python3": "3"},
        "python": {"sample": "1.0"}, "helpers": {}, "skills": {},
    }))
    signed = root / trust.MANIFEST
    signed.write_bytes(trust.manifest(root, "q35" if arch == "x86_64" else "virt", {}))
    _ssh("-Y", "sign", "-n", namespace, "-f", str(key), str(signed))
    return root


@pytest.fixture
def release(tmp_path, monkeypatch, keys, vm_capacity):
    image = _release(tmp_path / "release-a", "a", keys[0])
    signers = tmp_path / "authorized"
    _authorize(signers, keys[0])
    monkeypatch.setenv(trust.POLICY, str(signers))
    monkeypatch.setenv("RAPTOR_CC_VM_DIR", str(image))
    # Model trusted system ancestors in a user namespace. The actual
    # release files, signer list and all OpenSSH checks remain real.
    monkeypatch.setattr(config, "_check_parents", lambda *a, **kw: None)
    monkeypatch.setattr(VM, "host_platform", lambda: ("x86_64", "q35", "kvm"))
    monkeypatch.setattr(VM, "host_hypervisor", lambda: (tmp_path / "qemu", "q35", "kvm"))
    return SimpleNamespace(image=image, signers=signers, root=tmp_path, keys=keys)


def test_upgrade_rotation_revocation_and_explicit_rollback(release, monkeypatch):
    prior, new = release.keys
    seal = VM.discover().seal
    assert seal is not None
    statement = json.loads((release.image / trust.MANIFEST).read_bytes())
    assert statement["revision"] == "a" * 40 and statement["toolkit"]["cli_sha256"] == "c" * 64
    assert set(statement["sha256"]) == {"vmlinuz", "initramfs.cpio.gz", "agent-vm.json", "toolkit-inventory.json"}
    upgraded = _release(release.root / "release-b", "b", new)
    monkeypatch.setenv("RAPTOR_CC_VM_DIR", str(upgraded))
    assert not runner.check_agent_vm_available()
    _authorize(release.signers, prior, new)
    assert runner.check_agent_vm_available()
    with pytest.raises(ValueError):
        seal.check()
    monkeypatch.setenv("RAPTOR_CC_VM_DIR", str(release.image))
    assert runner.check_agent_vm_available()
    _authorize(release.signers, new)
    assert not runner.check_agent_vm_available()
    monkeypatch.setenv("RAPTOR_CC_VM_DIR", str(upgraded))
    assert runner.check_agent_vm_available()


def _launch(base):
    source = base / "input"
    source.mkdir()
    runner.run_agent_vm(
        [wire.AGENT], target=source, prompt="sample", timeout=10, env={}, proxy_hosts=[], caller_label="test",
    )


@pytest.mark.parametrize("file", [
    "vmlinuz", "initramfs.cpio.gz", "agent-vm.json", "toolkit-inventory.json", trust.MANIFEST, trust.SIGNATURE,
])
@pytest.mark.parametrize("change", ["absent", "altered"])
def test_reject_before_any_launch(release, monkeypatch, file, change):
    path = release.image / file
    if change == "absent":
        path.unlink()
    else:
        payload = path.read_bytes()
        path.write_bytes(b"X" + payload[1:] if file == trust.SIGNATURE else payload + b" ")
    for name in ("_boot", "_route", "snapshot"):
        monkeypatch.setattr(runner, name, lambda *a, **kw: pytest.fail("unverified image reached launch"))
    with pytest.raises(SandboxSetupError):
        _launch(release.root)


@pytest.mark.parametrize("kind", [
    "empty", "relative", "missing", "writable", "inside-image", "wildcard", "symlink",
    "hardlink", "manifest-link", "namespace", "platform", "protocol", "probe", "verifier",
])
def test_refuse_unsafe_or_incompatible_configuration(release, monkeypatch, kind):
    path = release.signers
    if kind in {"empty", "relative", "missing"}:
        monkeypatch.setenv(trust.POLICY, {"empty": "", "relative": "authorized", "missing": str(path) + ".old"}[kind])
    elif kind == "writable":
        path.chmod(0o620)
    elif kind == "inside-image":
        path = path.rename(release.image / "authorized")
        monkeypatch.setenv(trust.POLICY, str(path))
    elif kind == "wildcard":
        path.write_text(path.read_text().replace(trust.PRINCIPAL, "*"))
    elif kind in {"symlink", "manifest-link"}:
        if kind == "manifest-link":
            path = release.image / trust.MANIFEST
        path.symlink_to(path.rename(path.with_suffix(".old")))
    elif kind == "hardlink":
        (release.root / "link").hardlink_to(path)
    elif kind in {"namespace", "platform"}:
        options = {"namespace": "other-test"} if kind == "namespace" else {"arch": "aarch64"}
        other = _release(release.root / "other", "c", release.keys[0], **options)
        monkeypatch.setenv("RAPTOR_CC_VM_DIR", str(other))
    elif kind == "protocol":
        monkeypatch.setattr(wire, "VERSION", b"future")
    elif kind == "probe":
        (release.image / "probe-only").touch()
    elif kind == "verifier":
        monkeypatch.setattr(trust, "VERIFIER", str(release.root / "absent"))
    assert not runner.check_agent_vm_available()


def test_unsigned_compatibility_and_no_silent_downgrade(release, monkeypatch):
    monkeypatch.delenv(trust.POLICY)
    assert not runner.check_agent_vm_available()
    (release.image / trust.SIGNATURE).unlink()
    assert not runner.check_agent_vm_available()
    (release.image / trust.MANIFEST).unlink()
    assert VM.discover().seal is None
    monkeypatch.setenv(trust.POLICY, str(release.signers))
    assert not runner.check_agent_vm_available()


def test_revoke_after_admission_prevents_command_creation(release):
    vm = VM.discover()
    assert str(release.image / "vmlinuz") in runner._command(vm)
    _authorize(release.signers, release.keys[1])
    with pytest.raises(ValueError):
        runner._command(vm)


@pytest.mark.fresh_process
def test_replacement_during_boot_sends_zero_job_bytes(release, monkeypatch):
    observed = []

    @contextmanager
    def boot(vm):
        vm.check_seal()
        host, guest = socket.socketpair()
        with host, guest:
            replaced = release.image / "vmlinuz"
            swapped = release.image / "replacement"
            swapped.write_bytes(replaced.read_bytes())
            swapped.replace(replaced)
            guest.sendall(wire.frame(b"V", wire.VERSION))
            try:
                yield host
            finally:
                host.shutdown(socket.SHUT_WR)
                guest.settimeout(1)
                observed.append(guest.recv(1))

    monkeypatch.setattr(runner, "_boot", boot)
    monkeypatch.setattr(runner, "_route", lambda *a: nullcontext("unused"))
    with pytest.raises(SandboxSetupError):
        _launch(release.root)
    assert observed == [b""]


def test_manifest_command_is_create_only_and_redacts_failure(release, monkeypatch, capsys):
    signed = release.image / trust.MANIFEST
    expected = signed.read_bytes()
    monkeypatch.setattr(sys, "argv", ["manifest", "--check"])
    assert manifest.main() == 0
    monkeypatch.setattr(sys, "argv", ["manifest"])
    assert manifest.main() == 2
    (release.image / trust.SIGNATURE).unlink()
    assert manifest.main() == 2 and signed.read_bytes() == expected
    signed.unlink()
    assert manifest.main() == 0 and signed.read_bytes() == expected
    assert signed.stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(sys, "argv", ["manifest", "--check"])
    assert manifest.main() == 2
    out, err = capsys.readouterr()
    assert str(release.root) not in out + err


def test_doctor_checks_trust_before_opt_in_boot(release, monkeypatch):
    monkeypatch.setattr(VM, "system_qemu", lambda arch: release.root / "qemu")
    monkeypatch.setattr(VM, "check_accelerator", lambda name: None)
    monkeypatch.setattr(VM, "advertises_accelerator", lambda *a: True)
    monkeypatch.setattr(doctor, "_credential_route", lambda: ("proxy", "passed"))
    monkeypatch.setattr(doctor, "migration_required", lambda: None)
    monkeypatch.setattr(runner, "check_guest_boot", lambda: pytest.fail("boot was not allowed"))
    assert doctor.diagnose()["checks"]["signature"] == "verified"
    _authorize(release.signers, release.keys[1])
    report = doctor.diagnose(probe=True)
    assert report["checks"]["signature"] == "blocked" and report["boot"] == "blocked"
    assert str(release.root) not in json.dumps(report)


@pytest.mark.parametrize("kind", [
    "duplicate", "wrong-architecture", "debian", "no-cli", "schema", "oversize", "probe-marker",
])
def test_do_not_prepare_ambiguous_or_incomplete_manifest(release, kind):
    inventory = release.image / "toolkit-inventory.json"
    doc = json.loads(inventory.read_bytes())
    if kind == "duplicate":
        inventory.write_text('{"schema":1,' + inventory.read_text()[1:])
    elif kind == "oversize":
        inventory.write_bytes(b" " * (trust.MIB + 1))
    elif kind == "probe-marker":
        (release.image / "probe-only").symlink_to("missing")
    else:
        if kind == "wrong-architecture":
            doc["architecture"] = "aarch64"
        elif kind == "debian":
            doc["debian"]["python3"] = "other"
        elif kind == "no-cli":
            del doc["cli_sha256"]
        elif kind == "schema":
            doc["schema"] = True
        inventory.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        trust.manifest(release.image, "q35", {})


@pytest.mark.parametrize("stage", ["hypervisor", "files", "manifest"])
def test_image_io_timeout_is_a_setup_failure_not_an_expired_job(release, monkeypatch, stage):
    def unavailable(*args, **kwargs):
        raise TimeoutError("private-fixture")

    if stage == "manifest":
        monkeypatch.setattr(trust, "_read", unavailable)
    else:
        monkeypatch.setattr(VM, "host_hypervisor" if stage == "hypervisor" else "image_files", unavailable)
    monkeypatch.setattr(runner, "_boot", lambda *args: pytest.fail("unavailable image booted"))
    with pytest.raises(SandboxSetupError) as failure:
        _launch(release.root)
    assert "private-fixture" not in str(failure.value)


@pytest.mark.parametrize("stage", ["verifier", "hash", "discovery"])
def test_job_deadline_includes_signed_image_admission(release, monkeypatch, stage):
    now = [20.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(runner, "time", clock)
    monkeypatch.setattr(wire, "time", clock)

    def verify(cmd, **kwargs):
        assert kwargs["timeout"] == 0.25
        if stage == "verifier":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        if stage == "hash":
            now[0] += 0.5

    monkeypatch.setattr(trust, "subprocess", SimpleNamespace(
        run=verify, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError,
    ))
    discover = VM.discover

    def slow_discovery(**kwargs):
        vm = discover(**kwargs)
        assert stage == "discovery"
        now[0] += 0.5
        return vm

    monkeypatch.setattr(VM, "discover", slow_discovery)
    for name in ("_boot", "_route", "snapshot", "open_root"):
        monkeypatch.setattr(runner, name, lambda *a, **kw: pytest.fail("expired job progressed"))
    with pytest.raises(subprocess.TimeoutExpired) as error:
        runner.run_agent_vm([wire.AGENT], target=release.root, prompt="sample",
                            timeout=0.25, env={}, proxy_hosts=[], caller_label="test")
    assert error.value.timeout == 0.25 and error.value.output == b""


@pytest.mark.fresh_process
def test_probe_passes_its_remaining_budget_to_the_verifier(release, monkeypatch):
    def timeout(cmd, **kwargs):
        assert 0 < kwargs["timeout"] <= 3
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(runner, "_BOOT_TIMEOUT_S", 3)
    monkeypatch.setattr(runner, "_boot", lambda *args: pytest.fail("expired probe booted"))
    monkeypatch.setattr(trust, "subprocess", SimpleNamespace(
        run=timeout, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError,
    ))
    with pytest.raises(TimeoutError):
        runner.check_guest_boot()


def test_verifier_timeout_is_private_and_fails_closed(release, monkeypatch):
    def timed_out(cmd, **kwargs):
        assert cmd[0] == "/usr/bin/ssh-keygen"
        assert kwargs["timeout"] == 10 and kwargs["close_fds"]
        assert kwargs["env"].keys() == {"PATH", "HOME", "LANG"}
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        raise subprocess.TimeoutExpired(cmd, 10)

    monkeypatch.setattr(trust, "subprocess", SimpleNamespace(
        run=timed_out, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError,
    ))
    with pytest.raises(SandboxSetupError) as error:
        runner._runtime()
    assert str(release.root) not in str(error.value)


@pytest.mark.parametrize("policy", ["", "/operator/approved"])
@pytest.mark.parametrize("explicit", [True, False])
def test_worker_cannot_drop_or_redirect_operator_trust(monkeypatch, policy, explicit):
    from core.config import RaptorConfig
    from core.llm.dispatcher import spawn

    monkeypatch.setenv(trust.POLICY, policy)
    assert RaptorConfig.llm_routing_env()[trust.POLICY] == policy
    seen = []
    monkeypatch.setattr(spawn, "subprocess", SimpleNamespace(Popen=lambda cmd, **kw: seen.append(kw["env"])))
    dispatcher = SimpleNamespace(allocate_worker=lambda **kw: ("unused", os.open(os.devnull, os.O_RDONLY)))
    env = {trust.POLICY: "/job/override"} if explicit else None
    spawn.spawn_worker(dispatcher, ["unused"], label="fixture", env=env)
    assert seen[0][trust.POLICY] == policy
