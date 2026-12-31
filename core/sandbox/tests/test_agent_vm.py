"""Admission, handoff, wire limits and teardown without a host hypervisor."""

import fcntl
import json
import os
import select
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.config import agent_vm as config
from core.sandbox import SandboxSetupError
from core.sandbox.agent_vm import protocol as wire
from core.sandbox.agent_vm import capacity, runner, supervise
from core.sandbox.errors import AgentVMExecutionError
from core.testing.module_bindings import patch_module_attribute
from core.testing.proxy_scope import isolated_proxy_scope

# Real launch admission seals key registration for the life of its process.
pytestmark = pytest.mark.fresh_process


@pytest.fixture
def image(tmp_path, monkeypatch, vm_capacity):
    # Some runners map the system root to an overflow UID or provision
    # group-writable workspaces. Model trusted system ancestors, retaining
    # real file types, ownership and mode checks inside our private tree.
    class ImagePath(Path):
        def stat(self, *, follow_symlinks=True):
            if not self.is_relative_to(tmp_path):
                return SimpleNamespace(st_mode=0o40755, st_uid=0)
            return super().stat(follow_symlinks=follow_symlinks)

    monkeypatch.setattr(config, "Path", ImagePath)
    directory = tmp_path / "image"
    directory.mkdir(mode=0o700)
    for name in ("vmlinuz", "initramfs.cpio.gz"):
        path = directory / name
        path.write_bytes(b"fixture")
        path.chmod(0o600)
    monkeypatch.setenv("RAPTOR_CC_VM_DIR", str(directory))
    qemu = tmp_path / "qemu"
    qemu.write_bytes(b"fixture")
    qemu.chmod(0o755)
    monkeypatch.setattr(config, "shutil", SimpleNamespace(which=lambda exe, path: str(qemu)))
    monkeypatch.setattr(config, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(config, "platform", SimpleNamespace(machine=lambda: "arm64"))
    return directory


def test_hardware_acceleration_only(image, monkeypatch):
    mac = config.AgentVM.discover()
    assert (mac.machine, mac.accelerator) == ("virt", "hvf")
    monkeypatch.setattr(config.sys, "platform", "linux")
    monkeypatch.setattr(config.platform, "machine", lambda: "x86_64")
    access = os.access
    monkeypatch.setattr(config, "os", SimpleNamespace(
        **{**vars(os), "access": lambda p, m: p != "/dev/kvm" and access(p, m)},
    ))
    assert not runner.check_agent_vm_available()
    with pytest.raises(SandboxSetupError, match="kvm"):
        runner._runtime()
    monkeypatch.setattr(config.os, "access", lambda p, m: p == "/dev/kvm" or access(p, m))
    local_os = patch_module_attribute(monkeypatch, supervise, "os", "listxattr", lambda path: [], raising=False)
    linux = config.AgentVM.discover()
    assert (linux.machine, linux.accelerator) == ("q35", "kvm")
    monkeypatch.delattr(local_os, "listxattr")
    with pytest.raises(ValueError, match="readable file attributes"):
        config.AgentVM.discover()
    monkeypatch.setattr(config.sys, "platform", "unsupported")
    assert not runner.check_agent_vm_available()


@pytest.mark.parametrize("unsafe", ["permissions", "link", "missing", "relative", "probe", "parent", "no-qemu"])
def test_unsafe_or_unavailable_image_prevents_launch(image, unsafe, monkeypatch):
    if unsafe == "permissions":
        (image / "initramfs.cpio.gz").chmod(0o666)
    elif unsafe == "link":
        (image / "vmlinuz").rename(image / "real")
        (image / "vmlinuz").symlink_to("real")
    elif unsafe == "missing":
        (image / "vmlinuz").unlink()
    elif unsafe == "relative":
        monkeypatch.setenv("RAPTOR_CC_VM_DIR", "image")
    elif unsafe == "probe":
        (image / "probe-only").touch()
    elif unsafe == "parent":
        image.parent.chmod(0o777)
    else:
        monkeypatch.setattr(config.shutil, "which", lambda exe, path: None)
    assert not runner.check_agent_vm_available()
    forbidden = Mock(side_effect=AssertionError("must not launch"))
    monkeypatch.setattr(runner, "_boot", forbidden)
    with pytest.raises(SandboxSetupError):
        runner.run_agent_vm([wire.AGENT], target=image, env={}, prompt="private",
                            timeout=1, proxy_hosts=["example.invalid"], caller_label="test")
    forbidden.assert_not_called()


@pytest.mark.parametrize("mode", [0o644, 0o775, 0o757, 0o4755, 0o2755])
def test_unsafe_hypervisor_rejected_after_resolving_package_link(image, mode):
    link = image.parent / "qemu"
    binary = link.rename(image.parent / "packaged-qemu")
    link.symlink_to(binary)
    assert config.AgentVM.discover().qemu == binary
    binary.chmod(mode)
    with pytest.raises(SandboxSetupError, match="hypervisor"):
        runner._runtime()


def test_resolved_hypervisor_parent_cannot_be_publicly_writable(image):
    directory = image.parent / "package"
    directory.mkdir()
    link = image.parent / "qemu"
    binary = link.rename(directory / "bin")
    link.symlink_to(binary)
    directory.chmod(0o777)
    with pytest.raises(SandboxSetupError, match="directory permissions"):
        runner._runtime()


def test_no_host_agent_or_unsafe_launch_arguments(image):
    for cmd, timeout in [([], 10), (["/usr/bin/claude"], 10), ([wire.AGENT], 0),
                         ([wire.AGENT], float("nan")), ([wire.AGENT], float("inf"))]:
        with pytest.raises(SandboxSetupError):
            runner.run_agent_vm(cmd, target=image, timeout=timeout, prompt="",
                                env={}, caller_label="test", proxy_hosts=[])


def test_vm_process_is_closed_on_interrupt_without_inheriting_host(image, monkeypatch):
    vm = config.AgentVM.discover()
    spawn = Mock()
    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(
        Popen=spawn, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
    ))
    with (pytest.raises(KeyboardInterrupt), capacity.reserve(time.monotonic() + 5),
          runner._boot(vm) as sock):
        assert sock.fileno() >= 0
        assert spawn.call_args.kwargs["pass_fds"] == capacity.supervisor_fds()
        assert len(capacity.supervisor_fds()) == 1
        raise KeyboardInterrupt
    assert not capacity.supervisor_fds()
    args, kwargs = spawn.call_args
    cmd, = args
    assert cmd[:4] == [sys.executable, "-I", "-S", "-B"]
    assert Path(cmd[4]).name == "supervise.py"
    assert cmd[5:7] == [str(os.getpid()), str(vm.qemu)]
    assert "-nodefaults" in cmd and "-no-user-config" in cmd
    for name in ("-nic", "-monitor", "-display", "-serial"):
        assert cmd[cmd.index(name) + 1] == "none"
    assert not {"-net", "-netdev", "-drive", "-virtfs", "-fsdev", "-qmp"}.intersection(cmd)
    assert kwargs["cwd"] == "/" and kwargs["close_fds"] and kwargs["start_new_session"]
    assert set(kwargs["env"]) == {"PATH", "HOME", "LANG"}
    assert kwargs["stdin"] == subprocess.PIPE and kwargs["stdout"] >= 0
    spawn.return_value.stdin.close.assert_called_once()
    spawn.return_value.wait.assert_called_once_with(timeout=5)
    assert sock.fileno() == -1


@pytest.mark.parametrize("group", [True, False])
def test_forced_worker_death_stops_unresponsive_machine(tmp_path, group, vm_capacity):
    # The stand-in holds a kernel lock and ignores channel EOF. A released
    # lock proves that the machine actually exited, even on a host whose
    # init does not reap orphan zombies promptly.
    stand_in = """
import fcntl, os, sys, time
with open(sys.argv[1], "rb") as lease:
    fcntl.flock(lease, fcntl.LOCK_EX)
    os.write(1, b"!")
    time.sleep(15)
"""
    worker = """
import os, sys, time
from pathlib import Path
from core.sandbox.agent_vm import capacity, runner
capacity._ROOT = Path(sys.argv[-1]).parent
capacity._resources = lambda: (4, 8192)
os.environ.pop(capacity.MAX_GUESTS, None)
runner._command = lambda vm: [sys.executable, "-I", "-S", "-c", *sys.argv[1:]]
with capacity.reserve(time.monotonic() + 10), runner._boot(None) as channel:
    channel.settimeout(10)
    assert channel.recv(1) == b"!"
    print("ready", flush=True)
    time.sleep(15)
"""
    lease = tmp_path / "lease"
    lease.touch()
    with (lease.open("rb") as observer,
          subprocess.Popen([sys.executable, "-c", worker, stand_in, str(lease)],
                           start_new_session=True, stdout=subprocess.PIPE) as owner):
        try:
            assert select.select([owner.stdout], [], [], 15)[0]
            assert owner.stdout.readline() == b"ready\n"
            with pytest.raises(TimeoutError), capacity.reserve(time.monotonic() + 0.1):
                pytest.fail("second caller acquired the occupied slot")
            with pytest.raises(BlockingIOError):
                fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if group:
                os.killpg(owner.pid, signal.SIGKILL)
            else:
                owner.kill()
            assert owner.wait(timeout=5) == -signal.SIGKILL
            deadline = time.monotonic() + 4
            while True:
                try:
                    fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        pytest.fail("machine survived forced worker termination")
                    time.sleep(0.02)
            with capacity.reserve(deadline) as recovered:
                assert recovered.slots == 1
        finally:
            if owner.poll() is None:
                owner.kill()


@pytest.mark.parametrize("interrupted", [False, True])
def test_stalled_supervisor_triggers_private_group_cleanup(image, monkeypatch, interrupted):
    spawn = Mock()
    proc = spawn.return_value
    proc.returncode = None
    proc.wait.side_effect = [subprocess.TimeoutExpired([], 5), 0]
    kill_group = Mock()
    patch_module_attribute(monkeypatch, runner, "subprocess", "Popen", spawn)
    patch_module_attribute(monkeypatch, runner, "os", "killpg", kill_group)
    expected = KeyboardInterrupt if interrupted else wire.ProtocolError
    with pytest.raises(expected), runner._boot(config.AgentVM.discover()):
        if interrupted:
            raise KeyboardInterrupt
    kill_group.assert_called_once_with(proc.pid, signal.SIGKILL)
    assert proc.wait.call_count == 2


@pytest.mark.parametrize("stalled", [True, False])
def test_supervisor_teardown_failure_rejects_publication(image, monkeypatch, tmp_path, stalled):
    from contextlib import ExitStack, nullcontext

    target, output = tmp_path / "target", tmp_path / "out"
    target.mkdir()
    output.mkdir()
    supervisor = Mock(returncode=None)
    supervisor.wait.side_effect = [subprocess.TimeoutExpired([], 5), 0] if stalled else [1]

    def spawn(cmd, *, stdout, **kwargs):
        peer = stack.enter_context(socket.socket(fileno=os.dup(stdout)))
        peer.sendall(_READY + wire.frame(b"1", b"metered") + wire.frame(b"F", b"report.md") +
                     wire.frame(b"B", b"discard") + wire.frame(b"B") + _DONE)
        return supervisor

    patch_module_attribute(monkeypatch, runner, "subprocess", "Popen", spawn)
    patch_module_attribute(monkeypatch, runner, "os", "killpg", Mock())
    monkeypatch.setattr(runner, "_route", lambda *args: nullcontext("unused"))
    with ExitStack() as stack, pytest.raises(AgentVMExecutionError, match="supervisor") as failure:
        runner.run_agent_vm([wire.AGENT], target=target, output=output, env={}, prompt="fixture",
                            caller_label="test", timeout=10, proxy_hosts=[])
    assert failure.value.stdout == b"metered" and "metered" not in str(failure.value)
    assert not list(output.iterdir())


@pytest.fixture
def machine(image, tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_text("contents")
    output = tmp_path / "out"
    output.mkdir()
    state = SimpleNamespace(received=[], stopped=False, output=output, target=source)

    @contextmanager
    def boot(vm):
        host, guest = socket.socketpair()
        with host, guest:
            guest.sendall(state.reply)
            try:
                yield host
            finally:
                host.shutdown(socket.SHUT_WR)
                guest.settimeout(1)
                data = bytearray()
                while block := guest.recv(65536):
                    data.extend(block)
                while data:
                    tag, channel, length = wire.HEADER.unpack_from(data)
                    assert not channel
                    end = wire.HEADER.size + length
                    state.received.append((tag, bytes(data[wire.HEADER.size:end])))
                    del data[:end]
                state.stopped = True

    @contextmanager
    def route(*args):
        yield "unused"

    def run(reply, **kwargs):
        state.reply = reply
        return runner.run_agent_vm(
            kwargs.pop("cmd", [wire.AGENT, "-p"]), target=kwargs.pop("target", source),
            env={"USER": "test"}, prompt="user 🦖",
            system_prompt="instructions", timeout=kwargs.pop("timeout", 3),
            proxy_hosts=["example.invalid"], caller_label="test", output=output, **kwargs,
        )

    state.run = run
    monkeypatch.setattr(runner, "_boot", boot)
    monkeypatch.setattr(runner, "_route", route)
    return state


_READY = wire.frame(b"V", wire.VERSION) + wire.frame(b"A")
_DONE = wire.frame(b"R", bytes(4))


def test_handshake_and_captured_streams(machine):
    reply = _READY + wire.frame(b"1", b"\xff") + wire.frame(b"2", b"message")
    reply += wire.frame(b"F", b"report.md") + wire.frame(b"B", b"ok") + wire.frame(b"B") + _DONE
    proc = machine.run(reply, recheck=lambda: False)
    assert machine.stopped and proc.returncode == 0
    assert proc.stdout == "\ufffd" and proc.stderr == "message"
    assert proc.sandbox_info["backend"] == "vm"
    assert proc.sandbox_info["vm_slot_limit"] == 1 and proc.sandbox_info["vm_queue_seconds"] >= 0
    assert (machine.output / "report.md").read_bytes() == b"ok"
    assert [tag for tag, data in machine.received] == [b"J", b"F", b"B", b"F", b"G"]
    job = json.loads(machine.received[0][1])
    assert job["args"] == ["-p"] and job["prompt"] == "user 🦖"
    assert job["system_prompt"] == "instructions"
    assert job["roots"] == [str(machine.target), str(machine.output)]


@pytest.mark.parametrize("placement", ["target", "context", "output", "file", "alias", "missing"])
def test_credential_path_blocks_before_guest_boot(machine, monkeypatch, tmp_path, placement):
    context = tmp_path / "context"
    context.mkdir()
    root = {"output": machine.output, "missing": machine.output,
            "context": context}.get(placement, machine.target)
    config = root / "private-models.json"
    if placement != "missing":
        config.write_text('{"private":"synthetic"}')
        config.chmod(0o600)
    if placement == "alias":
        (tmp_path / "other-name").symlink_to(config)
        config = tmp_path / "other-name"
    monkeypatch.setenv("RAPTOR_CONFIG", str(config))
    with pytest.raises(SandboxSetupError, match="protected credential"):
        machine.run(_READY + _DONE, context_dirs=(context,),
                    target=config if placement == "file" else machine.target)
    assert not machine.received and not machine.stopped


def test_signing_key_directory_and_descendants_never_enter_guest(machine, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(machine.target))
    private = machine.target / "raptor" / "private"
    private.mkdir(parents=True)
    (private / "key").write_text("synthetic")
    for path in (machine.target, private.parent, private, private / "key"):
        with pytest.raises(SandboxSetupError, match="protected credential"):
            machine.run(_READY + _DONE, target=path)
    assert not machine.received and not machine.stopped


def test_override_does_not_expose_default_models_config(machine, tmp_path, monkeypatch):
    home = tmp_path / "home"
    default = home / ".config" / "raptor"
    default.mkdir(parents=True)
    (default / "models.json").write_text("synthetic")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RAPTOR_CONFIG", str(tmp_path / "other.json"))
    with pytest.raises(SandboxSetupError, match="protected credential"):
        machine.run(_READY + _DONE, context_dirs=(default,))
    assert not machine.received and not machine.stopped


def test_single_file_grant_copies_no_siblings(machine):
    target = machine.target / "file"
    (machine.target / "other").write_text("private")
    cmd = [wire.AGENT, "--add-dir", str(target)]
    machine.run(_READY + _DONE, target=target, cmd=cmd)
    job = json.loads(machine.received[0][1])
    assert job["file_target"] == str(target)
    assert job["roots"] == [str(target), str(machine.output)]
    assert job["args"] == ["--add-dir", str(target.parent)]
    assert cmd[-1] == str(target)
    assert [body for tag, body in machine.received if tag == b"B"] == [b"contents"]


def test_only_explicit_prior_run_is_staged(machine):
    prior = machine.target / "out"
    for name in ("included", "excluded"):
        run = prior / name
        run.mkdir(parents=True)
        (run / "report.md").write_text(name)
        (run / ".raptor-run.json").write_text("metadata")
    machine.run(_READY + _DONE, context_dirs=(prior / "included",))
    assert sorted(body for tag, body in machine.received if tag == b"B") == [
        b"contents", b"included",
    ]


def test_standalone_and_context_inventory_leave_host_locks_behind(machine, tmp_path, monkeypatch):
    from core.inventory import save_checklist

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    prior = tmp_path / "prior"
    prior.mkdir()
    (machine.target / "checklist.lock").write_text("source")
    for run in (machine.output, prior):
        save_checklist(run, {"files": [{"path": "file"}]})
        assert (run / "checklist.lock").is_file()
    machine.run(_READY + _DONE, context_dirs=(prior,))
    paths = {Path(os.fsdecode(value[wire.MTIME.size:]))
             for tag, value in machine.received if tag == b"F" and value}
    assert paths == {machine.target / "file", machine.target / "checklist.lock",
                     machine.output / "checklist.json", prior / "checklist.json"}


@pytest.mark.parametrize("layout", ["single", "sharded", "absent"])
def test_pinned_project_inventory_is_input_only(machine, tmp_path, monkeypatch, layout):
    from core import inventory
    from core.project import project
    from core.run import metadata, pin

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(project, "PROJECTS_DIR", tmp_path / "registry")
    monkeypatch.setattr(pin, "_frozen_pins", {})
    project.ProjectManager().create("fixture", str(machine.target), output_dir=str(tmp_path))
    prior = tmp_path / "prior"
    prior.mkdir()
    doc = {"files": [{"path": "file"}], "target_path": str(machine.target)}
    if layout != "absent":
        if layout == "sharded":
            monkeypatch.setattr(inventory, "_MAX_CHECKLIST_BYTES", 1)
        inventory.save_checklist(tmp_path, doc)
    for run in (machine.output, prior):
        pin.freeze_run_pin(run, "fixture", "argv")
        metadata._setup_checklist_symlink(run, target=str(machine.target))
        assert (run / "checklist.json").readlink() == Path("../checklist.json")
    (tmp_path / "private.md").write_text("unrelated")
    reply = _READY + wire.frame(b"F", b"validation-report.md") + wire.frame(b"B", b"ok")
    machine.run(reply + wire.frame(b"B") + _DONE, context_dirs=(prior,))
    contents = [body for tag, body in machine.received if tag == b"B" and body != b"contents"]
    assert [json.loads(data) for data in contents] == ([] if layout == "absent" else [doc, doc])
    assert (machine.output / "checklist.json").is_symlink()
    assert (machine.output / "validation-report.md").read_text() == "ok"


@pytest.mark.parametrize("case", [
    "unregistered", "other-link", "redirect", "foreign", "corrupt", "tampered", "protected",
])
def test_unverified_project_checklist_cannot_reach_guest(machine, tmp_path, monkeypatch, case):
    from core.run import pin

    monkeypatch.setattr(pin, "pin_project_dir", lambda _: None if case == "unregistered" else tmp_path)
    private = tmp_path / "private"
    private.write_text('{"private":"synthetic"}')
    slot = tmp_path / "checklist.json"
    if case == "redirect":
        slot.symlink_to(private)
    elif case == "foreign":
        slot.write_text(json.dumps({"target_path": str(tmp_path / "other")}))
    elif case == "corrupt":
        slot.write_text("not a checklist")
    elif case == "tampered":
        from core.inventory import checklist_frame_mac

        monkeypatch.setattr(checklist_frame_mac, "frame_provenance",
                            lambda *args: checklist_frame_mac.FRAME_TAMPERED)
        slot.write_text('{"files":[]}')
    else:
        slot.write_bytes(private.read_bytes())
        if case == "protected":
            monkeypatch.setenv("RAPTOR_CONFIG", str(slot))
    (machine.output / slot.name).symlink_to("../private" if case == "other-link" else "../checklist.json")
    with pytest.raises(SandboxSetupError):
        machine.run(_READY + _DONE)
    assert not any(tag == b"G" or b"synthetic" in data for tag, data in machine.received)


@pytest.mark.parametrize("version", [wire.PROBE_VERSION, b"raptor-agent-vm/3"])
def test_wrong_handshake_gets_no_job(machine, version):
    with pytest.raises(SandboxSetupError, match="handshake"):
        machine.run(wire.frame(b"V", version))
    assert machine.stopped and not machine.received


def test_queue_timeout_precedes_boot_and_route_registration(machine, monkeypatch):
    monkeypatch.setattr(runner, "_route", lambda *args: pytest.fail("queued job bound a route"))
    with capacity.reserve(time.monotonic() + 5), pytest.raises(subprocess.TimeoutExpired):
        machine.run(_READY + _DONE, timeout=0.25)
    assert not machine.stopped and not machine.received


def test_boot_timeout_never_sends_job_or_misreports_call_deadline(machine, monkeypatch):
    monkeypatch.setattr(runner, "_BOOT_TIMEOUT_S", 0.05)
    with pytest.raises(SandboxSetupError, match="boot timed out"):
        machine.run(b"", timeout=120)
    assert machine.stopped and not machine.received


def test_short_job_deadline_also_bounds_boot(machine, monkeypatch):
    # Force expiry at the handshake. Admission itself can take more than
    # a few milliseconds on a loaded host, before a VM has even started.
    handshake = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(runner, "_expect", handshake)
    with pytest.raises(subprocess.TimeoutExpired):
        machine.run(b"", timeout=10)
    handshake.assert_called_once()
    assert handshake.call_args.args[1] <= time.monotonic() + 10
    assert machine.stopped and not machine.received


def test_recheck_prevents_launch_after_snapshot(machine):
    with pytest.raises(SandboxSetupError, match="target changed"):
        machine.run(_READY, recheck=lambda: True)
    assert machine.stopped
    assert machine.received[-1] == (b"F", b"")
    assert not any(tag == b"G" for tag, _ in machine.received)


def test_writable_output_cannot_contain_read_only_grants(machine):
    nested = machine.output / "prior"
    nested.mkdir()
    for context in (machine.output, nested):
        with pytest.raises(SandboxSetupError, match="overlapping"):
            machine.run(_READY + _DONE, context_dirs=(context,))
    assert not machine.received and not machine.stopped


def test_image_never_enters_snapshot(image, machine):
    with pytest.raises(SandboxSetupError, match="VM runtime"):
        machine.run(_READY + _DONE, context_dirs=(image,))
    assert not machine.received and not machine.stopped


@pytest.mark.parametrize("reply", [
    wire.frame(b"X"), wire.frame(b"O", b"destination", 1), wire.frame(b"D", b"", 1),
    wire.HEADER.pack(b"1", 0, wire.CHUNK + 1), wire.frame(b"F", b"../host.json"),
    wire.frame(b"F", b"file.md") + _DONE,
])
def test_bad_response_after_commit_is_not_a_retryable_setup_error(machine, reply):
    with pytest.raises(OSError, match="execution or report transfer failed"):
        machine.run(_READY + reply)
    assert machine.stopped and machine.received[-1] == (b"G", b"")
    assert not list(machine.output.iterdir())


def test_timeout_preserves_partial_capture_and_tears_down(machine, monkeypatch):
    # Give admission its normal budget. Limit only the relay that waits
    # for the missing end-of-job frame.
    relay = wire.relay

    def short_relay(fd, *, deadline, **kwargs):
        relay(fd, deadline=min(deadline, time.monotonic() + 0.5), **kwargs)

    monkeypatch.setattr(wire, "relay", short_relay)
    with pytest.raises(subprocess.TimeoutExpired) as failure:
        machine.run(_READY + wire.frame(b"2", b"partial"))
    assert machine.stopped and failure.value.stderr == b"partial"


@pytest.mark.parametrize("phase", ["boot", "relay"])
def test_batch_cancellation_interrupts_vm_and_preserves_other_batches(machine, monkeypatch, phase):
    from core.sandbox.agent_vm.cancellation import ReviewBatch, current_batch

    batch, other = ReviewBatch(), ReviewBatch()
    module, name = (runner, "_expect") if phase == "boot" else (wire, "relay")
    original = getattr(module, name)

    def interrupt(*args, **kwargs):
        assert current_batch() is batch
        batch.cancel(KeyboardInterrupt())
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, interrupt)
    host, peer = socket.socketpair()
    with host, peer, other.watch(host):
        with pytest.raises(OSError, match="cancelled"):
            batch.run(lambda: machine.run(b"" if phase == "boot" else _READY))
        peer.sendall(b"ok")
        assert host.recv(2) == b"ok"
    assert machine.stopped and current_batch() is None
    assert any(tag == b"G" for tag, _ in machine.received) is (phase == "relay")


def test_only_child_socket_or_per_job_enforced_proxy(short_sock_dir, hermetic_invalid_dns):
    for path in (short_sock_dir / "llm.sock", short_sock_dir / "llm-child.sock"):
        path.touch()
        with pytest.raises(SandboxSetupError), runner._route([], path, "test", []):
            pytest.fail("accepted non-socket")
    with pytest.raises(SandboxSetupError), runner._route([], None, "test", []):
        pytest.fail("accepted empty allowlist")
    events = []
    with isolated_proxy_scope():
        from core.sandbox.proxy import get_proxy
        # An unrelated, broader route must not widen this guest's policy.
        get_proxy(["denied.invalid"])
        with runner._route(["allowed.invalid"], None, "test", events) as path:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect(path)
                client.sendall(b"CONNECT denied.invalid:443 HTTP/1.1\r\nHost: denied.invalid:443\r\n\r\n")
                assert b" 403 " in client.recv(4096)
        assert not Path(path).parent.exists()
    assert any(e["result"] == "denied_host" for e in events)


def test_protocol_rejects_backlog_and_expired_deadline(monkeypatch):
    with pytest.raises(TimeoutError):
        wire.remaining(time.monotonic() - 1)
    monkeypatch.setattr(wire, "MAX_PENDING", 1)
    a, b = socket.socketpair()
    with a, b:
        with pytest.raises(wire.ProtocolError, match="backlog"):
            wire._Link(a.fileno(), Mock()).send(b"large")


def test_original_journal_guard_precedes_vm_setup(monkeypatch, tmp_path):
    from core.security import _journal_execution_policy as policy

    def refuse():
        raise policy.OriginalJournalExecutionUnsupported("protected journal")

    monkeypatch.setattr(policy, "refuse_unsupported_original_journal_execution", refuse)
    monkeypatch.setattr(runner, "_runtime", Mock(side_effect=AssertionError))
    with pytest.raises(policy.OriginalJournalExecutionUnsupported):
        runner.run_agent_vm([wire.AGENT], target=tmp_path, prompt="", timeout=1,
                            env={}, proxy_hosts=[], caller_label="test")
