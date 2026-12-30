"""Offline boot tests for the explicit --probe image. See docs/agent-vm.md."""

from __future__ import annotations

import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core.config.agent_vm import AgentVM
from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm import runner
from core.testing.module_bindings import patch_module_attribute
from core.testing.proxy_scope import isolated_proxy_scope

pytestmark = [pytest.mark.integration, pytest.mark.fresh_process]


@pytest.fixture
def guest(monkeypatch, tmp_path):
    location = os.environ.get("AGENT_VM_TEST_IMAGE")
    if not location:
        pytest.skip("Set AGENT_VM_TEST_IMAGE to a vm/agent/build --probe image")
    image = Path(location).resolve(strict=True)
    assert (image / "probe-only").is_file()
    arch = os.environ.get("AGENT_VM_TEST_ARCH", platform.machine())
    arch = "aarch64" if arch == "arm64" else arch
    assert arch in ("x86_64", "aarch64")
    qemu = os.environ.get("AGENT_VM_TEST_QEMU") or shutil.which(f"qemu-system-{arch}")
    assert qemu
    accel = os.environ.get("AGENT_VM_TEST_ACCEL", "hvf" if sys.platform == "darwin" else "kvm")
    assert accel in ("hvf", "kvm", "tcg")
    vm = AgentVM(
        Path(qemu).resolve(strict=True), image / "vmlinuz", image / "initramfs.cpio.gz",
        "virt" if arch == "aarch64" else "q35", accel,
    )
    monkeypatch.setattr(runner, "_runtime", lambda: vm)
    # On a shared CPU a software-emulated kernel can take over a minute
    # to unpack its initramfs. Only the synthetic probe gets extra time.
    if accel == "tcg":
        monkeypatch.setattr(runner, "_BOOT_TIMEOUT_S", 180.0)
    # Different handshakes prevent the probe from being used in production
    # and prevent this test from launching the real CLI.
    monkeypatch.setattr(wire, "VERSION", wire.PROBE_VERSION)
    target = tmp_path / "target"
    target.mkdir()
    (target / "source.txt").write_text("source 🦖")
    os.utime(target / "source.txt", ns=(0, 1_600_000_000_123_456_789))
    outside = tmp_path / "host-only"
    outside.write_text("private")
    (target / "link").symlink_to(outside)
    (target / ".env").write_text("private")

    def run(message, **kwargs):
        single = kwargs.pop("single", False)
        private = [outside, target / "link", target / ".env"]
        if single:
            sibling = target / "sibling.txt"
            sibling.write_text("not granted")
            private.append(sibling)
        request = {
            "message": message, "target": str(target),
            "private": [str(p) for p in private],
            "run": bool(kwargs.get("output")),
            "fresh_inventory": kwargs.pop("fresh_inventory", False),
            "hang": kwargs.pop("hang", False),
        }
        return runner.run_agent_vm(
            [wire.AGENT, "--system-prompt-file", wire.PROMPT],
            prompt=json.dumps(request), system_prompt="system 🦖", env={},
            target=target / "source.txt" if single else target, proxy_hosts=["allowed.invalid"],
            caller_label="test-guest", timeout=kwargs.pop("timeout", 210), **kwargs,
        )

    yield run
    assert (target / "source.txt").read_text() == "source 🦖"
    assert outside.read_text() == "private"


@pytest.mark.parametrize("layout", ["standalone", "project", "fresh"])
def test_guest_with_child_route(guest, tmp_path, short_sock_dir, monkeypatch, layout):
    from core.inventory import save_checklist
    from core.run import pin

    path = short_sock_dir / "llm-child.sock"
    output = tmp_path / "out"
    output.mkdir()
    record = output / ".raptor-run.json"
    record.write_text("host-only")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    inventory = {"target_path": str(tmp_path / "target"), "files": [{"path": "source.txt"}]}
    project = layout == "project"
    fresh = layout == "fresh"
    slot = (tmp_path if project else output) / "checklist.json"
    if not fresh:
        save_checklist(slot.parent, inventory)
    if project:
        monkeypatch.setattr(pin, "pin_project_dir", lambda run: tmp_path)
        (output / slot.name).symlink_to("../checklist.json")
    lock = slot.with_suffix(".lock")
    before = None if fresh else (slot.read_bytes(), lock.read_bytes())
    entries = set(output.iterdir())
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.listen()
        server.settimeout(210)

        def reply():
            client, _ = server.accept()
            with client:
                client.settimeout(5)
                assert client.recv(4, socket.MSG_WAITALL) == b"ping"
                client.sendall(b"pong")

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(reply)
            try:
                proc = guest("ping", dispatcher=path, output=output, fresh_inventory=fresh)
                future.result()
            finally:
                # Also release accept() if the machine refused to boot.
                if not future.done():
                    with socket.socket(socket.AF_UNIX) as wake:
                        wake.connect(str(path))
    assert proc.returncode == 0, proc.stderr
    # An unstamped guest copy may also emit an inventory provenance warning.
    assert proc.stderr.endswith("probe stderr\n")
    assert json.loads(proc.stdout) == {
        "uid": 1000, "groups": [], "interfaces": ["lo"], "home": "/run/agent-home",
        "mtime_ns": (tmp_path / "target/source.txt").stat().st_mtime_ns,
        "source": "source 🦖", "system": "system 🦖", "can_write": False,
        "private": [], "port": False, "cwd": str(output), "reply": "pong",
    }
    assert set(output.iterdir()) == entries | {output / "report.md"}
    assert (output / slot.name).is_symlink() is project
    if fresh:
        assert not slot.exists() and not lock.exists()
    else:
        assert (slot.read_bytes(), lock.read_bytes()) == before
    assert record.read_text() == "host-only"
    assert (output / "report.md").read_text() == "guest report"


def test_guest_with_denied_connect(guest, hermetic_invalid_dns):
    with isolated_proxy_scope():
        proc = guest("CONNECT denied.invalid:443 HTTP/1.1\r\nHost: denied.invalid:443\r\n\r\n",
                     single=True)
    assert proc.returncode == 0, proc.stderr
    checks = json.loads(proc.stdout)
    assert checks["source"] == "source 🦖" and not checks["private"] and not checks["can_write"]
    assert " 403 " in checks["reply"]
    assert checks["cwd"] == "/run/work"
    assert any(e["result"] == "denied_host" for e in proc.sandbox_info["proxy_events"])


@pytest.mark.parametrize("cancel", [False, True], ids=["deadline", "batch-interrupt"])
def test_timeout_reaps_machine(guest, monkeypatch, cancel):
    from core.sandbox.agent_vm.cancellation import ReviewBatch

    launched = []
    popen = subprocess.Popen

    def record(*args, **kwargs):
        proc = popen(*args, **kwargs)
        if "-nic" in args[0]:
            launched.append(proc)
        return proc

    patch_module_attribute(monkeypatch, runner, "subprocess", "Popen", record)
    timeout = runner._BOOT_TIMEOUT_S + 15
    if cancel:
        # Interrupt from another thread only after the CLI is running and
        # the host relay has read its first output. No boot-time guesses.
        ready = threading.Event()
        batch = ReviewBatch()
        receive = runner.Result.receive

        def observe(result, tag, data):
            done = receive(result, tag, data)
            if b"probe stderr\n" in result.stderr:
                ready.set()
            return done

        def interrupt():
            assert ready.wait(timeout)
            batch.cancel(KeyboardInterrupt())

        monkeypatch.setattr(runner.Result, "receive", observe)
        with isolated_proxy_scope(), ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(interrupt)
            try:
                with pytest.raises(OSError, match="cancelled"):
                    batch.run(lambda: guest("", hang=True, timeout=timeout))
            finally:
                ready.set()
            job.result()
    else:
        with isolated_proxy_scope(), pytest.raises(subprocess.TimeoutExpired) as exc:
            guest("", hang=True, timeout=timeout)
        assert exc.value.stderr == b"probe stderr\n"
    assert len(launched) == 1 and launched[0].returncode is not None
