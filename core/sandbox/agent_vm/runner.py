"""Host side of a one-shot agent VM, independent of the host process sandbox."""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from core.config.agent_vm import AgentVM, check_backend
from core.sandbox.errors import AgentVMExecutionError, SandboxSetupError
from core.security.mac_key import _guard_key_launch, existing_key_launch_exclusions
from core.source.streams import owned_fd

from . import capacity, credentials, records
from . import protocol as wire
from .cancellation import current_batch
from .transfer import Result, check_identity, open_root, prepare_checklists, protected_objects, snapshot

_SETUP = "See docs/agent-vm.md for guest installation and host requirements."
_BOOT_TIMEOUT_S = 60.0


def require_supported_backend() -> None:
    try:
        check_backend()
    except ValueError as exc:
        raise SandboxSetupError(str(exc), _SETUP) from exc


def _runtime(*, deadline: float | None = None) -> AgentVM:
    try:
        return AgentVM.discover(deadline=deadline)
    except TimeoutError as exc:
        if deadline is not None:
            raise
        raise SandboxSetupError("Timed out reading the agent VM image", _SETUP) from exc
    except OSError as exc:
        raise SandboxSetupError("Missing or unreadable agent VM image", _SETUP) from exc
    except ValueError as exc:
        raise SandboxSetupError(str(exc), _SETUP) from exc


def check_agent_vm_available() -> bool:
    """Check admission, including any required signatures. Always handshake at launch."""
    try:
        _runtime()
        capacity.limit()
    except SandboxSetupError:
        return False
    return True


def _command(vm: AgentVM) -> list[str]:
    require_supported_backend()
    vm.check_seal()
    # No default devices, disks, virtfs, NIC, QMP, interactive monitor or
    # inherited user configuration. No guest-controlled value goes on argv.
    return [
        str(vm.qemu), "-no-user-config", "-nodefaults", "-no-reboot",
        "-machine", f"{vm.machine},dump-guest-core=off", "-accel", vm.accelerator,
        "-cpu", "max" if vm.accelerator == "tcg" else "host",
        "-m", str(capacity.GUEST_MIB), "-smp", str(capacity.VCPUS),
        "-display", "none", "-monitor", "none", "-serial", "none", "-nic", "none",
        "-kernel", str(vm.kernel), "-initrd", str(vm.initrd),
        "-append", "quiet panic=1 rdinit=/init",
        "-device", "virtio-serial-pci",
        "-chardev", "stdio,id=agent,signal=off",
        "-device", "virtserialport,chardev=agent,name=raptor",
    ]


@contextlib.contextmanager
def _boot(vm: AgentVM) -> Iterator[socket.socket]:
    """Own the VM through every exit, including partial setup and interrupts."""
    host, child = socket.socketpair()
    with host, child:
        supervisor = Path(__file__).with_name("supervise.py").resolve(strict=True)
        proc = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", str(supervisor), str(os.getpid()), *_command(vm)],
            cwd="/", close_fds=True, start_new_session=True,
            pass_fds=capacity.supervisor_fds(),
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C"},
            stdin=subprocess.PIPE, stdout=child.fileno(), stderr=subprocess.DEVNULL,
        )
        completed = False
        trace = records.current()
        if trace:
            trace.cleanup = "unconfirmed"
        try:
            child.close()
            yield host
            completed = True
        finally:
            if trace:
                trace.move("cleanup")
            try:
                assert proc.stdin is not None
                proc.stdin.close()
                status = proc.wait(timeout=5)
            except BaseException as exc:
                # Even a wedged supervisor cannot hold teardown open. Only
                # this job's private process group can receive the signal.
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                if not isinstance(exc, subprocess.TimeoutExpired):
                    raise
                # Do not mask an active cancellation, timeout or boot error.
                # After a terminal frame, fail before report publication and
                # retain the captured envelope through the protocol handler.
                if completed:
                    raise wire.ProtocolError("VM supervisor teardown timed out") from exc
            else:
                if trace and status == 0:
                    trace.cleanup = "reaped"
                if completed and status != 0:
                    raise wire.ProtocolError("VM supervisor exited abnormally")


def check_child_socket(dispatcher: Path) -> None:
    """Inspect the child route without connecting or requesting credentials."""
    if (not dispatcher.is_absolute() or dispatcher.name != "llm-child.sock"
            or dispatcher.is_symlink() or not dispatcher.is_socket()):
        raise SandboxSetupError("Agent VM requires the dispatcher child socket")
    directory_info = dispatcher.parent.stat()
    socket_info = dispatcher.lstat()
    if (directory_info.st_uid != os.geteuid() or directory_info.st_mode & 0o077
            or socket_info.st_uid != os.geteuid() or socket_info.st_nlink != 1):
        raise SandboxSetupError("Unsafe dispatcher socket or directory")


@contextlib.contextmanager
def _route(
    hosts: Sequence[str], dispatcher: Path | None, label: str, events: list[dict],
) -> Iterator[str]:
    """Provide the relay a single fixed destination, never a guest-selected one."""
    if dispatcher is not None:
        check_child_socket(dispatcher)
        yield str(dispatcher)
        return

    from core.sandbox.proxy import get_proxy, lane_socket_path, make_lane_dir

    if not hosts:
        raise SandboxSetupError("An agent VM requires a provider allowlist")
    proxy = get_proxy(hosts)
    with contextlib.ExitStack() as cleanup:
        directory = make_lane_dir()
        cleanup.callback(shutil.rmtree, directory, ignore_errors=True)
        path = lane_socket_path(directory)
        proxy.bind_unix(path, label=label, allowed_hosts=hosts, allowed_ports=[443])
        cleanup.callback(proxy.unbind_unix, path)
        if not proxy.enforce_unix_lane(path):
            raise SandboxSetupError("Could not enforce the agent VM proxy policy")
        token = proxy.register_sandbox(caller_label=label, lane_key=path)
        try:
            yield path
        finally:
            events.extend(proxy.unregister_sandbox(token))


def _expect(sock: socket.socket, deadline: float, data: bytes) -> None:
    """The only pre-execution responses are two fixed, short acknowledgements."""
    while data:
        sock.settimeout(wire.remaining(deadline))
        packet = sock.recv(len(data))
        if not packet or not data.startswith(packet):
            raise wire.ProtocolError("missing or incompatible agent VM handshake")
        data = data[len(packet):]


def check_guest_boot() -> None:
    """Accept the production greeting and tear down before sending a single frame."""
    require_supported_backend()
    deadline = time.monotonic() + _BOOT_TIMEOUT_S
    with capacity.reserve(deadline):
        _probe(deadline)


@_guard_key_launch
def _probe(deadline: float) -> None:
    vm = _runtime(deadline=deadline)
    wire.remaining(deadline)
    with _boot(vm) as sock:
        _expect(sock, deadline, wire.frame(b"V", wire.VERSION))
        vm.check_seal()
        require_supported_backend()


def run_agent_vm(
    cmd: list[str], *, target: Path, prompt: str, timeout: float,
    env: dict[str, str], proxy_hosts: Sequence[str], caller_label: str,
    system_prompt: str | None = None, output: Path | None = None,
    context_dirs: Sequence[Path] = (), events_output: Path | None = None,
    dispatcher: Path | None = None, recheck: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a delegated agent. Only a confirmed pre-launch error can be retried.

    The caller declares the input roots and optional run directory. There is
    no writable host share. Read-only delegations have no output capability.
    """
    # Preserve the original execution-policy boundary at the backend too.
    from core.security._journal_execution_policy import refuse_unsupported_original_journal_execution
    refuse_unsupported_original_journal_execution()
    if not cmd or cmd[0] != wire.AGENT or not math.isfinite(timeout) or timeout <= 0:
        raise SandboxSetupError("Invalid agent VM command or timeout")
    require_supported_backend()
    env = credentials.checked_environment(dispatcher, env, proxy_hosts)
    batch = current_batch()
    if batch:
        batch.check()
    deadline = time.monotonic() + timeout
    try:
        vm = _runtime(deadline=deadline)
        wire.remaining(deadline)
    except TimeoutError as exc:
        raise subprocess.TimeoutExpired(cmd, timeout, output=b"", stderr=b"") from exc
    trace = records.current()
    if trace:
        trace.runtime = "qemu-one-shot-v1"
        trace.accelerator = vm.accelerator if vm.accelerator in ("kvm", "hvf", "tcg") else "unknown"
        trace.revision = vm.revision
        trace.manifest = vm.seal.manifest_sha256 if vm.seal else None
    committed = False
    result = None
    events: list[dict] = []
    evidence = events_output or output
    try:
        with contextlib.ExitStack() as roots_stack:
            roots = {}
            inputs = (target, *context_dirs)
            # A writable ancestor would let the agent rename a read-only
            # input tree. A separate output *inside* the target is safe:
            # snapshot() prunes nested grants and stages each exactly once.
            if output is not None and any(p.is_relative_to(output) for p in inputs):
                raise wire.ProtocolError("overlapping agent VM grants")
            grants = dict.fromkeys((*inputs, output) if output is not None else inputs)
            # A copied flock does not synchronize with its host counterpart.
            # Guest helpers also rightly refuse a lock owned by the stager.
            # Leave run-local locks behind, preserving ordinary source files.
            excluded = {path / "checklist.lock" for path in grants if path != target}
            if evidence:
                excluded.add(evidence)
            denied = protected_objects(grants)
            for path in grants:
                if any(p.is_relative_to(path) for p in (vm.kernel, vm.initrd, vm.qemu)):
                    raise wire.ProtocolError("VM runtime inside a snapshot root")
                roots[path] = roots_stack.enter_context(owned_fd(open_root(
                    path, allow_file=path == target and path not in context_dirs,
                )))
                check_identity(os.fstat(roots[path]), denied)
            if output is not None:
                from core.sandbox._protected_paths import require_config_outside_writable
                require_config_outside_writable([output], descriptors=[roots[output]])

            # Reading a signed inventory can acquire a verification key.
            # Complete that operation before freezing the child exclusions.
            projects = prepare_checklists(roots, target, denied, deadline)
            result = Result(allow_reports=output is not None)
            file_target = stat.S_ISREG(os.fstat(roots[target]).st_mode)
            args = cmd[1:]
            if file_target:
                # --add-dir accepts directories. Only the named file will
                # exist in its synthetic parent inside the guest.
                for index in range(1, len(args)):
                    if args[index - 1] == "--add-dir" and args[index] == str(target):
                        args[index] = str(target.parent)
            job = json.dumps({
                "args": args, "env": env, "prompt": prompt,
                "file_target": str(target) if file_target else None,
                "system_prompt": system_prompt, "timeout": timeout,
                "roots": [str(p) for p in roots], "output": str(output) if output else None,
            }, ensure_ascii=False).encode()
            if len(job) > wire.MAX_JOB:
                raise wire.ProtocolError("agent VM request size limit exceeded")

            @_guard_key_launch
            def launch() -> None:
                nonlocal committed
                # The operator's selection can change while waiting for a slot.
                require_supported_backend()
                blocked = denied | frozenset(
                    (dev, ino) for dev, ino, _ in existing_key_launch_exclusions()
                )
                for descriptor in roots.values():
                    check_identity(os.fstat(descriptor), blocked)
                if not projects.sources.isdisjoint(blocked):
                    raise wire.ProtocolError("VM inventory reaches a protected credential object")
                wire.remaining(deadline)
                if batch:
                    batch.check()
                with (
                    _route(proxy_hosts, dispatcher, caller_label, events) as peer,
                    _boot(vm) as sock,
                    batch.watch(sock) if batch else contextlib.nullcontext(),
                ):
                    def send(tag: bytes, data: bytes) -> None:
                        # Recheck every input frame. The final grant has its own
                        # check immediately before entering the committed state.
                        if not committed:
                            require_supported_backend()
                        sock.settimeout(wire.remaining(deadline))
                        sock.sendall(wire.frame(tag, data))
                        if trace:
                            trace.sent(tag, data)

                    def receive(tag: bytes, data: bytes) -> bool:
                        done = result.receive(tag, data)
                        if trace and tag in (b"1", b"2", b"B"):
                            trace.received(len(data))
                        return done

                    boot_deadline = time.monotonic() + _BOOT_TIMEOUT_S
                    try:
                        _expect(sock, min(deadline, boot_deadline), wire.frame(b"V", wire.VERSION))
                    except TimeoutError as exc:
                        if deadline <= boot_deadline:
                            raise  # The overall job deadline was the limiting one.
                        raise wire.ProtocolError("agent VM boot timed out before the handshake") from exc
                    # The supervisor opens QEMU's paths after admission. Refuse
                    # concurrent replacement or key rotation before any job bytes.
                    vm.check_seal()
                    if trace:
                        trace.move("transfer")
                    send(b"J", job)
                    snapshot(roots, send, exclude=excluded,
                             deadline=deadline, denied=blocked, projects=projects)
                    _expect(sock, deadline, wire.frame(b"A"))
                    if trace:
                        trace.transferred = True
                    if recheck and recheck():
                        raise wire.ProtocolError("target changed during VM input preparation")
                    if batch:
                        batch.check()
                    require_supported_backend()
                    # From this point a lost connection may mean a *billed* job.
                    committed = True
                    send(b"G", b"")
                    if trace:
                        trace.move("running")
                    wire.relay(sock.fileno(), deadline=deadline, peer=peer, receive=receive)

                if output is not None:
                    # A create-only operation can still fill an absent config
                    # slot. Revalidate before publishing to the pinned directory.
                    check_identity(os.fstat(roots[output]), protected_objects([output]))
                    result.publish(roots[output])

            if trace:
                trace.move("queued")
            with capacity.reserve(deadline, batch.check if batch else None) as reservation:
                if trace:
                    trace.slots = reservation.slots
                    trace.move("booting")
                launch()
    except TimeoutError as exc:
        raise subprocess.TimeoutExpired(
            cmd, timeout, output=bytes(result.stdout) if result else b"",
            stderr=bytes(result.stderr) if result else b"",
        ) from exc
    except (OSError, ValueError, RuntimeError, wire.ProtocolError) as exc:
        # Do not interpolate hostile paths, guest bytes or credentials.
        if batch and batch.failure is not None:
            if trace:
                trace.cancelled = True
            raise AgentVMExecutionError(
                "Agent VM cancelled with its review batch",
                stdout=bytes(result.stdout) if committed and result else b"",
            ) from exc
        detail = str(exc) if isinstance(exc, wire.ProtocolError) else type(exc).__name__
        if committed:
            raise AgentVMExecutionError(
                f"Agent VM execution or report transfer failed ({detail})",
                stdout=bytes(result.stdout) if result else b"",
            ) from exc
        raise SandboxSetupError(f"Agent VM setup failed ({detail})", _SETUP) from exc
    finally:
        if events and evidence:
            from core.sandbox.context import _persist_proxy_events
            _persist_proxy_events(events, output=str(evidence), target=str(target))

    assert result.status is not None
    completed = subprocess.CompletedProcess(
        cmd, result.status, result.stdout.decode(errors="replace"), result.stderr.decode(errors="replace"),
    )
    completed.sandbox_info = {  # type: ignore[attr-defined]
        "backend": "vm", "accelerator": vm.accelerator, "proxy_events": events,
        "vm_slot_limit": reservation.slots, "vm_queue_seconds": reservation.queue_seconds,
        "proxy_enforcement": "dispatcher" if dispatcher else "vm",
    }
    return completed
