"""No real account, SDK, hypervisor, provider connection or target."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from core.config import agent_vm as config
from core.llm import cc_agent
from core.llm.dispatcher import client
from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm import runner
from core.testing.module_bindings import patch_module_attribute
from vm.agent import doctor

VM = config.AgentVM


@pytest.fixture
def ready(tmp_path, monkeypatch, vm_capacity):
    image = tmp_path / "private-fixture"
    image.mkdir(mode=0o700)
    for name in ("vmlinuz", "initramfs.cpio.gz"):
        (image / name).write_bytes(b"fixture")
    (image / "agent-vm.json").write_text(json.dumps({
        "schema": 1, "revision": "a" * 40, "architecture": "x86_64",
        "protocol": wire.VERSION.decode("ascii"),
    }))
    for name in ("RAPTOR_LLM_SOCKET", "RAPTOR_NO_CLAUDE", "CLAUDE_CODE_USE_BEDROCK",
                 "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", *doctor.ANTHROPIC_FIRST_PARTY_AUTH_VARS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RAPTOR_CC_VM_DIR", str(image))
    monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", "env")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "private-fixture")
    monkeypatch.setattr(doctor, "cc_transport_disabled", lambda: False)
    monkeypatch.setattr(doctor, "migration_required", lambda: None)
    monkeypatch.setattr(config, "_check_parents", lambda *a, **kw: None)
    monkeypatch.setattr(VM, "host_platform", lambda: ("x86_64", "q35", "kvm"))
    binary = tmp_path / "private-hypervisor"
    binary.write_bytes(b"fixture")
    binary.chmod(0o700)
    patch_module_attribute(monkeypatch, config, "shutil", "which", lambda *a, **kw: str(binary))
    monkeypatch.setattr(VM, "check_accelerator", lambda name: None)
    monkeypatch.setattr(VM, "advertises_accelerator", lambda *args: True)

    def forbidden(*args, **kwargs):
        pytest.fail("A diagnostic must never acquire credentials, relay traffic or dispatch a job")

    for obj, name in ((client, "mint_child_token"), (cc_agent, "_guest_env"),
                      (runner, "run_agent_vm"), (runner, "_route"), (runner, "snapshot")):
        monkeypatch.setattr(obj, name, forbidden)
    return image


@pytest.mark.skipif(sys.platform != "linux", reason="Linux parent-death signal")
@pytest.mark.parametrize("unreadable", [False, True])
def test_ineligible_qemu_is_blocked_before_accelerator_query_or_boot(ready, monkeypatch, unreadable):
    from core.sandbox.agent_vm import supervise

    def attrs(binary):
        if unreadable:
            raise PermissionError("private-fixture")
        return ["security.capability"]

    patch_module_attribute(monkeypatch, supervise, "os", "listxattr", attrs)
    monkeypatch.setattr(VM, "advertises_accelerator", Mock(side_effect=AssertionError))
    monkeypatch.setattr(runner, "check_guest_boot", Mock(side_effect=AssertionError))
    report = doctor.diagnose(probe=True)
    assert report["checks"]["qemu"] == report["boot"] == "blocked"
    assert "private-fixture" not in json.dumps(report)
    assert not runner.check_agent_vm_available()


def test_static_check_does_not_boot_or_expose_values(ready, monkeypatch, capsys):
    monkeypatch.setattr(runner, "_boot", lambda *a: pytest.fail("unexpected boot"))
    monkeypatch.setattr(sys, "argv", ["doctor", "--json"])
    assert doctor.main() == 0
    out, err = capsys.readouterr()
    assert not err and "private" not in out and str(ready) not in out
    result = json.loads(out)
    assert result["status"] == "static_checks_passed" and result["boot"] == "not_requested"
    assert result["checks"]["protocol"] == "declared"
    assert result["credential_route"] == "standalone"
    assert result["vm_slot_limit"] == 1


def test_probe_refuses_invalid_capacity_before_boot(ready, monkeypatch):
    monkeypatch.setenv("RAPTOR_CC_VM_MAX_GUESTS", "")
    monkeypatch.setattr(runner, "check_guest_boot", lambda: pytest.fail("unexpected boot"))
    result = doctor.diagnose(probe=True)
    assert result["status"] == "blocked" and result["checks"]["capacity"] == "blocked"
    assert result["vm_slot_limit"] == 0 and result["boot"] == "blocked"


@pytest.mark.parametrize("reason,check", [
    ("missing", "image"), ("permissions", "image"), ("probe-only", "image"),
    ("version", "protocol"), ("architecture", "protocol"), ("invalid", "protocol"),
    ("large", "protocol"), ("symlink", "protocol"), ("writable", "protocol"),
    ("no-accel", "accelerator"), ("no-qemu", "qemu"), ("platform", "platform"),
])
def test_preflight_stops_before_unsafe_or_impossible_boot(ready, monkeypatch, reason, check):
    declaration = ready / "agent-vm.json"
    if reason == "missing":
        (ready / "vmlinuz").rename(ready / "elsewhere")
    elif reason == "permissions":
        (ready / "initramfs.cpio.gz").chmod(0o666)
    elif reason == "probe-only":
        (ready / "probe-only").touch()
    elif reason in ("version", "architecture"):
        doc = json.loads(declaration.read_text())
        doc["protocol" if reason == "version" else "architecture"] = "private-fixture"
        declaration.write_text(json.dumps(doc))
    elif reason in ("invalid", "large"):
        declaration.write_bytes(b"!" * (4200 if reason == "large" else 3))
    elif reason == "symlink":
        declaration.symlink_to(declaration.rename(ready / "other"))
    elif reason == "writable":
        declaration.chmod(0o666)
    elif reason == "no-accel":
        monkeypatch.setattr(VM, "advertises_accelerator", lambda *a: False)
    elif reason == "no-qemu":
        monkeypatch.setattr(VM, "system_qemu", Mock(side_effect=ValueError("private-fixture")))
    else:
        monkeypatch.setattr(VM, "host_platform", Mock(side_effect=ValueError("private-fixture")))
    monkeypatch.setattr(runner, "check_guest_boot", lambda: pytest.fail("must not boot"))
    result = doctor.diagnose(probe=True)
    assert result["checks"][check] == "blocked" and result["boot"] == "blocked"
    assert result["remediation"] and doctor.EXIT[result["status"]] == 2
    assert "private-fixture" not in json.dumps(result)
    if check == "protocol":
        with pytest.raises(ValueError):
            VM.discover()


@pytest.mark.fresh_process
@pytest.mark.parametrize("greeting", ["compatible", "old", "probe", "silent"])
def test_legacy_image_probe_only_reads_the_greeting_and_closes(ready, monkeypatch, greeting):
    (ready / "agent-vm.json").rename(ready / "old")
    assert doctor.diagnose()["status"] == "unverified"
    exited = []

    @contextmanager
    def boot(vm):
        host, peer = socket.socketpair()
        with peer, host:
            if greeting != "silent":
                version = {"compatible": wire.VERSION, "old": b"old", "probe": wire.PROBE_VERSION}[greeting]
                peer.sendall(wire.frame(b"V", version))
            try:
                yield host
            finally:
                host.shutdown(socket.SHUT_WR)
                assert peer.recv(1) == b""
                exited.append(True)

    # The probe starts its deadline before queueing and key admission.
    # Model 250 ms of elapsed setup without sleeping or changing the wire clock.
    started = time.monotonic() - 0.25
    expect = runner._expect

    def handshake(channel, deadline, data):
        assert deadline == started + runner._BOOT_TIMEOUT_S
        if greeting == "silent":
            # Bound only the deliberately unanswered read. Keep the real
            # admission budget and never extend the caller's deadline.
            deadline = min(deadline, time.monotonic() + 0.1)
        expect(channel, deadline, data)

    patch_module_attribute(monkeypatch, runner, "time", "monotonic", lambda: started)
    monkeypatch.setattr(runner, "_boot", boot)
    monkeypatch.setattr(runner, "_expect", handshake)
    result = doctor.diagnose(probe=True)
    assert exited == [True]
    if greeting == "compatible":
        assert result["boot"] == "verified" and result["status"] == "boot_verified"
        assert result["checks"]["protocol"] == "verified"
    else:
        assert result["boot"] == "failed" and doctor.EXIT[result["status"]] == 1
        assert result["remediation"]


def test_diagnose_proxy_route_checks_both_sockets_without_connecting(ready, monkeypatch):
    with tempfile.TemporaryDirectory(dir="/tmp") as temp, socket.socket(socket.AF_UNIX) as worker, \
            socket.socket(socket.AF_UNIX) as child:
        parent = Path(temp)
        admin = parent / "llm.sock"
        monkeypatch.setenv("RAPTOR_LLM_SOCKET", str(admin))
        monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", "proxy")
        assert doctor.diagnose()["checks"]["credentials"] == "blocked"
        child.bind(str(parent / "llm-child.sock"))
        assert doctor.diagnose()["checks"]["credentials"] == "blocked"
        worker.bind(str(admin))
        result = doctor.diagnose()
        assert result["credential_route"] == "proxy" and result["checks"]["credentials"] == "passed"
        assert temp not in json.dumps(result)
        parent.chmod(0o750)
        assert doctor.diagnose()["checks"]["credentials"] == "blocked"


@pytest.fixture
def dispatcher_route(ready, monkeypatch):
    with tempfile.TemporaryDirectory(dir="/tmp") as temp, socket.socket(socket.AF_UNIX) as worker, \
            socket.socket(socket.AF_UNIX) as child:
        admin = Path(temp) / "llm.sock"
        worker.bind(str(admin))
        child.bind(str(admin.with_name("llm-child.sock")))
        monkeypatch.setenv("RAPTOR_LLM_SOCKET", str(admin))
        monkeypatch.setenv(doctor.credentials.POLICY, "dispatcher-only")
        for name in cc_agent._MODEL_VARS:
            monkeypatch.delenv(name, raising=False)
        yield


def test_dispatcher_model_probe_never_logs_unrelated_settings(dispatcher_route, monkeypatch, capsys, caplog):
    monkeypatch.setenv("RAPTOR_CC_MODEL", "offline-model")
    monkeypatch.setenv("RAPTOR_CC_FALLBACK_MODEL", "*")
    monkeypatch.setenv("RAPTOR_CC_EFFORT", "private-effort-fixture")
    monkeypatch.setattr(sys, "argv", ["doctor", "--json"])
    assert doctor.main() == 2
    out, err = capsys.readouterr()
    assert json.loads(out)["checks"]["credentials"] == "blocked"
    assert "private-effort-fixture" not in out + err + caplog.text


@pytest.mark.parametrize("primary,default,expected", [
    ("", "session-default", "unverified"),
    ("session-default", "session-default", "unverified"),
    ("session-default", "offline-model", "passed"),
    ("offline-model", "session-default", "passed"),
])
def test_dispatcher_session_default_resolution(dispatcher_route, monkeypatch, primary, default, expected):
    monkeypatch.setenv("RAPTOR_CC_MODEL", primary)
    monkeypatch.setenv("ANTHROPIC_MODEL", default)
    assert doctor.diagnose()["checks"]["credentials"] == expected


@pytest.mark.parametrize("name", ["RAPTOR_CC_FALLBACK_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL"])
def test_dispatcher_rejects_unresolved_secondary_model(dispatcher_route, monkeypatch, name):
    monkeypatch.setenv("RAPTOR_CC_MODEL", "offline-model")
    monkeypatch.setenv(name, "session-default")
    assert doctor.diagnose()["checks"]["credentials"] == "blocked"


@pytest.mark.parametrize("mode", ["missing", "disabled", "migration", "invalid"])
def test_boot_is_independent_of_credential_readiness(ready, monkeypatch, mode):
    if mode == "missing":
        monkeypatch.delenv("ANTHROPIC_API_KEY")
    elif mode == "disabled":
        monkeypatch.setattr(doctor, "cc_transport_disabled", lambda: True)
    elif mode == "migration":
        monkeypatch.setattr(doctor, "migration_required", lambda: "private-fixture")
    else:
        monkeypatch.setenv("RAPTOR_CC_CREDENTIAL_MODE", "private-fixture")
    monkeypatch.setattr(runner, "check_guest_boot", lambda: None)
    result = doctor.diagnose(probe=True)
    assert result["boot"] == "verified"
    assert doctor.EXIT[result["status"]] == (3 if mode == "missing" else 2)
    assert "private-fixture" not in json.dumps(result)


def test_bedrock_pair_requires_runtime_resolution_but_bearer_is_direct(ready, monkeypatch):
    monkeypatch.setitem(sys.modules, "botocore", None)
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "private-fixture")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "private-fixture")
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    result = doctor.diagnose()
    assert result["checks"]["credentials"] == result["status"] == "unverified"
    assert "botocore" in str(result["remediation"])
    assert "private-fixture" not in json.dumps(result)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "private-fixture")
    assert doctor.diagnose()["checks"]["credentials"] == "passed"


def test_capability_query_gets_a_clean_environment(monkeypatch):
    def query(args, **kwargs):
        assert set(kwargs["env"]) == {"LANG", "HOME", "PATH"}
        assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["cwd"] == "/"
        return b"1" if args[0].endswith("sysctl") else b"Accelerators supported: tcg hvf"

    patch_module_attribute(monkeypatch, config, "subprocess", "check_output", query)
    assert VM.advertises_accelerator(Path("/trusted"), "hvf")
    assert not VM.advertises_accelerator(Path("/trusted"), "kvm")
