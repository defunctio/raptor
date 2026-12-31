"""Backend refusals with fake credentials, socket-pair guests and no live CLI."""

import json
import os
import stat
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.config import RaptorConfig
from core.config import agent_vm as config
from core.llm import cc_agent as agent
from core.llm.dispatcher import spawn
from core.sandbox import SandboxSetupError
from core.sandbox.agent_vm import capacity, credentials, records, runner
from core.sandbox.tests.test_agent_vm import _DONE, _READY
from core.sandbox.tests.test_agent_vm import image as image
from core.sandbox.tests.test_agent_vm import machine as machine
from core.testing.module_bindings import patch_module_attribute
from vm.agent import acceptance, benchmark, doctor
from vm.agent import firecracker_check as inventory


def _forbidden(*args, **kwargs):
    pytest.fail("Unexpected work on a blocked request")


@pytest.mark.fresh_process
@pytest.mark.parametrize("selection", [None, "qemu"])
def test_only_default_or_explicit_qemu_uses_current_runtime(machine, selection, monkeypatch):
    if selection is None:
        monkeypatch.delenv(config.BACKEND, raising=False)
    else:
        monkeypatch.setenv(config.BACKEND, selection)
    assert config.requested_backend() == "qemu"
    assert runner.check_agent_vm_available()
    ledger = agent.AgentSpend()

    @records.capture
    def dispatch(*, ledger):
        return machine.run(_READY + _DONE, timeout=20)

    assert dispatch(ledger=ledger).returncode == 0
    assert ledger.vm_record["runtime"] == "qemu-one-shot-v1"
    assert ledger.vm_record["protocol"] == runner.wire.VERSION.decode()
    assert machine.stopped and machine.received[-1] == (b"G", b"")
    assert config.BACKEND not in json.loads(machine.received[0][1])["env"]


@pytest.mark.parametrize("selection", ["", "QEMU", " qemu", "qemu ", "private-fixture", "firecracker"])
def test_refusal_precedes_runtime_work_and_credential_setup(image, selection, monkeypatch):
    monkeypatch.setenv(config.BACKEND, "qemu")
    admitted = config.AgentVM.discover()
    monkeypatch.setenv(config.BACKEND, selection)
    for owner, name in (
        (config.AgentVM, "host_hypervisor"), (agent, "_guest_models"),
        (agent, "_setup_cc_proxy_credentials"), (credentials, "checked_environment"),
        (capacity, "reserve"), (runner, "_route"), (runner, "_boot"),
    ):
        monkeypatch.setattr(owner, name, _forbidden)
    assert not runner.check_agent_vm_available()
    with pytest.raises(ValueError, match="dispatch is blocked"):
        config.AgentVM.discover()
    with pytest.raises(SandboxSetupError, match="dispatch is blocked"):
        runner._command(admitted)
    with pytest.raises(SandboxSetupError, match="dispatch is blocked"):
        runner.check_guest_boot()
    with pytest.raises(SandboxSetupError, match="dispatch is blocked"):
        runner.run_agent_vm(
            [agent.GUEST_AGENT], target=image, env={}, prompt="offline", timeout=1,
            proxy_hosts=["example.invalid"], caller_label="fixture",
        )
    ledger = agent.AgentSpend()
    with pytest.raises(SandboxSetupError, match="dispatch is blocked") as refusal:
        agent.run_cc_agent(
            agent.CCDispatchConfig(claude_bin=agent.GUEST_AGENT), target=image,
            prompt="offline", caller_label="fixture", recheck=lambda: False, ledger=ledger,
        )
    record = ledger.vm_record
    assert record["exit_reason"] == "setup_error"
    assert record["runtime"] is record["protocol"] is None
    assert record["cleanup"] == record["settlement"] == "not_started"
    assert "private-fixture" not in str(refusal.value) + json.dumps(record)


@pytest.mark.parametrize("selection", ["", "private-fixture", "firecracker", "qemu"])
def test_operator_setting_survives_reduced_worker_environment(monkeypatch, selection):
    monkeypatch.setenv(config.BACKEND, selection)
    assert RaptorConfig.llm_routing_env()[config.BACKEND] == selection
    popen = Mock()
    monkeypatch.setattr(spawn, "subprocess", SimpleNamespace(Popen=popen))
    dispatcher = SimpleNamespace(allocate_worker=lambda **kw: ("unused", os.open(os.devnull, os.O_RDONLY)))
    spawn.spawn_worker(dispatcher, ["unused"], label="fixture", env={config.BACKEND: "qemu"})
    assert popen.call_args.kwargs["env"][config.BACKEND] == selection


def test_change_before_credential_setup(monkeypatch, tmp_path, cc_spawn_machinery_enabled):
    def change(configured, **kwargs):
        monkeypatch.setenv(config.BACKEND, "firecracker")
        return configured, {}, ()

    monkeypatch.setenv(config.BACKEND, "qemu")
    monkeypatch.setenv(credentials.POLICY, "dispatcher-only")
    monkeypatch.setattr(agent, "_guest_models", change)
    monkeypatch.setattr(agent, "_setup_cc_proxy_credentials", _forbidden)
    monkeypatch.setattr("core.sandbox.run_agent_vm", _forbidden)
    with pytest.raises(SandboxSetupError, match="Firecracker"):
        agent.run_cc_agent(
            agent.CCDispatchConfig(claude_bin=agent.GUEST_AGENT), target=tmp_path,
            prompt="offline", caller_label="fixture", recheck=lambda: False,
        )


@pytest.mark.parametrize("emulated", [True, False])
def test_probe_tools_refuse_before_creating_a_clean_environment(monkeypatch, emulated):
    monkeypatch.setenv(config.BACKEND, "firecracker")
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(acceptance, "_trusted", lambda _: True)
    monkeypatch.setattr(acceptance, "_hypervisor", _forbidden)
    summary = acceptance.run("a" * 40, emulated=emulated)
    assert summary["status"] == "refused" and summary["reason"] == "backend_blocked"
    assert summary["confirmed_boots"] == 0
    assert benchmark.run("a" * 40, 1, emulated, None)["status"] == "refused"


@pytest.mark.fresh_process
def test_change_while_queued_stops_before_route(machine, monkeypatch):
    reserve = capacity.reserve

    @contextmanager
    def change(*args):
        with reserve(*args) as slot:
            monkeypatch.setenv(config.BACKEND, "firecracker")
            yield slot

    monkeypatch.setattr(capacity, "reserve", change)
    monkeypatch.setattr(runner, "_route", _forbidden)
    with pytest.raises(SandboxSetupError, match="Firecracker"):
        machine.run(_READY + _DONE, timeout=20)
    assert not machine.stopped and not capacity.supervisor_fds()


@pytest.mark.fresh_process
@pytest.mark.parametrize("point", ["greeting", "transfer", "grant"])
def test_changed_policy_stops_without_grant(machine, monkeypatch, point):
    expect = runner._expect
    snapshot = runner.snapshot

    def after_greeting(*args):
        expect(*args)
        monkeypatch.setenv(config.BACKEND, "firecracker")

    def during_transfer(*args, **kwargs):
        monkeypatch.setenv(config.BACKEND, "firecracker")
        snapshot(*args, **kwargs)

    def before_grant():
        if point == "grant":
            monkeypatch.setenv(config.BACKEND, "firecracker")
        return False

    if point == "greeting":
        monkeypatch.setattr(runner, "_expect", after_greeting)
    if point == "transfer":
        monkeypatch.setattr(runner, "snapshot", during_transfer)
    with pytest.raises(SandboxSetupError, match="Firecracker"):
        machine.run(_READY + _DONE, timeout=20, recheck=before_grant)
    tags = [tag for tag, _ in machine.received]
    assert machine.stopped and not capacity.supervisor_fds()
    assert tags == {"greeting": [], "transfer": [b"J"], "grant": [b"J", b"F", b"B", b"F"]}[point]


def _header(machine, kind=2):
    data = bytearray(64)
    data[:7] = b"\x7fELF\x02\x01\x01"
    data[16:18] = kind.to_bytes(2, "little")
    data[18:20] = machine.to_bytes(2, "little")
    return bytes(data)


@pytest.fixture
def system_dir(image, monkeypatch):
    directory = config.Path(image.parent / "bin")
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(inventory, "_SYSTEM_DIRS", (directory,))
    monkeypatch.setattr(inventory, "_KVM", directory / "kvm")
    return directory


@pytest.mark.parametrize("arch,machine,kind", [("x86_64", 62, 2), ("aarch64", 183, 3)])
def test_headers_and_access_never_authorize_boot(system_dir, monkeypatch, arch, machine, kind):
    monkeypatch.setenv(config.BACKEND, "firecracker")
    monkeypatch.setattr(config.AgentVM, "host_platform", lambda: (arch, "unused", "kvm"))
    monkeypatch.setattr(config.AgentVM, "host_hypervisor", _forbidden)
    monkeypatch.setattr(config.AgentVM, "image_files", _forbidden)
    monkeypatch.setattr(doctor, "_credential_route", _forbidden)
    monkeypatch.setattr(runner, "check_guest_boot", _forbidden)
    monkeypatch.setattr(inventory, "_device", lambda: "accessible")
    for name in ("firecracker", "jailer"):
        binary = system_dir / name
        binary.write_bytes(_header(machine, kind))
        binary.chmod(0o755)
    report = doctor.diagnose(probe=True)
    assert report["backend"] == "firecracker" and report["architecture"] == arch
    assert report["status"] == report["boot"] == "blocked" and report["vm_slot_limit"] == 0
    assert report["credential_route"] == report["credential_policy"] == "skipped"
    assert report["checks"] == {
        "platform": "passed", "kvm_device": "accessible", "firecracker": "header_matches",
        "jailer": "header_matches", "backend": "blocked",
    }
    assert str(system_dir) not in json.dumps(report)


@pytest.mark.parametrize("fault", [
    "missing", "multiple", "link", "directory", "fifo", "mode", "suid", "sgid", "noexec",
    "writable-parent", "linked-parent", "truncated", "class", "endian", "other-arch", "other-type",
    "replaced", "changed", "read-error",
])
def test_static_binary_screen(system_dir, monkeypatch, fault):
    binary = system_dir / "firecracker"
    if fault == "missing":
        assert inventory._binary("firecracker", "x86_64") == "missing"
        return
    if fault == "link":
        binary.symlink_to(system_dir / "unused")
    elif fault == "directory":
        binary.mkdir()
    elif fault == "fifo":
        os.mkfifo(binary)
    else:
        header = _header(62)
        binary.write_bytes({
            "truncated": header[:40], "class": header[:4] + b"\x01" + header[5:],
            "endian": header[:5] + b"\x02" + header[6:], "other-arch": _header(183),
            "other-type": _header(62, 1),
        }.get(fault, header))
        binary.chmod({"mode": 0o775, "suid": 0o4755, "sgid": 0o2755, "noexec": 0o644}.get(fault, 0o755))
    if fault == "writable-parent":
        system_dir.chmod(0o777)
    elif fault == "linked-parent":
        link = system_dir.parent / "alias"
        link.symlink_to(system_dir)
        monkeypatch.setattr(inventory, "_SYSTEM_DIRS", (link,))
    elif fault == "multiple":
        alternate = system_dir.parent / "alternate"
        alternate.mkdir()
        (alternate / "firecracker").mkdir()
        monkeypatch.setattr(inventory, "_SYSTEM_DIRS", (alternate, system_dir))
    elif fault == "replaced":
        other = system_dir / "other"
        other.write_bytes(_header(62))
        patch_module_attribute(monkeypatch, inventory, "os", "open", lambda *a: os.open(other, os.O_RDONLY))
    elif fault == "changed":
        def read(fd, length):
            data = os.read(fd, length)
            binary.chmod(0o600)
            return data

        patch_module_attribute(monkeypatch, inventory, "os", "read", read)
    elif fault == "read-error":
        patch_module_attribute(monkeypatch, inventory, "os", "read", Mock(side_effect=OSError("private-fixture")))
    assert inventory._binary("firecracker", "x86_64") == "blocked"


def test_static_device_screen_never_opens_device(system_dir, monkeypatch):
    patch_module_attribute(monkeypatch, inventory, "os", "open", _forbidden)
    assert inventory._device() == "missing"
    inventory._KVM.touch()
    assert inventory._device() == "blocked"
    fake = SimpleNamespace(lstat=lambda: SimpleNamespace(st_mode=stat.S_IFCHR))
    monkeypatch.setattr(inventory, "_KVM", fake)
    for allowed in (True, False):
        access = Mock(return_value=allowed)
        patch_module_attribute(monkeypatch, inventory, "os", "access", access)
        assert inventory._device() == ("accessible" if allowed else "blocked")
        access.assert_called_once_with(fake, os.R_OK | os.W_OK)


@pytest.mark.parametrize("selection", ["", "private-fixture", "firecracker"])
@pytest.mark.parametrize("probe", [False, True])
def test_cli_refuses_invalid_choices_and_non_linux_hosts(monkeypatch, capsys, selection, probe):
    monkeypatch.setenv(config.BACKEND, selection)
    monkeypatch.setattr(config.AgentVM, "host_platform", lambda: ("aarch64", "virt", "hvf"))
    monkeypatch.setattr(inventory, "_device", _forbidden)
    monkeypatch.setattr(inventory, "_binary", _forbidden)
    monkeypatch.setattr(doctor, "_credential_route", _forbidden)
    monkeypatch.setattr(runner, "check_guest_boot", _forbidden)
    assert doctor.main(["--json"] + (["--probe"] if probe else [])) == 2
    stdout, stderr = capsys.readouterr()
    assert not stderr and "private-fixture" not in stdout
    report = json.loads(stdout)
    assert report["status"] == "blocked"
    assert report["boot"] == ("blocked" if probe else "not_requested")
    if selection == "firecracker":
        assert report["checks"]["platform"] == "blocked"
        assert report["checks"]["kvm_device"] == "skipped"
    else:
        assert report["backend"] == "invalid" and report["checks"] == {"backend": "blocked"}
