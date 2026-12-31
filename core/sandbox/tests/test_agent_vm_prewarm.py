"""Offline tests for the generated one-boot experiment. Never start a VM."""

import json
import os
import socket
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.config.agent_vm import AgentVM
from core.sandbox.agent_vm import capacity, credentials, runner
from core.sandbox.agent_vm import protocol as wire
from core.testing.module_bindings import patch_module_attribute
from vm.agent import benchmark
from vm.agent import prewarm_check as check


@pytest.fixture
def experiment(tmp_path, monkeypatch, vm_capacity):
    image = tmp_path / "probe"
    image.mkdir()
    for name in ("probe-only", "kernel", "initrd", "agent-vm.json", "tool"):
        (image / name).write_bytes(b"generated")
    machine = AgentVM(image / "tool", image / "kernel", image / "initrd", "q35", "tcg")
    events = []
    now = [time.monotonic()]
    state = SimpleNamespace(
        events=events, greeting=wire.frame(b"V", wire.PROBE_VERSION),
        counter=0, machine=machine, root=tmp_path, freeze=False, now=now,
    )

    def pause(read, write, error, delay):
        if delay:
            now[0] += delay
        return [], [], []

    @contextmanager
    def observe(vm, stamps):
        assert capacity.supervisor_fds()
        assert credentials.required()
        stamps["start"] = now[0]
        yield [object()]
        events.append("reaped")

    @contextmanager
    def boot(vm):
        assert not events or events[-1] == "reaped"
        events.append("boot")
        assert capacity.supervisor_fds()
        vm.check_seal()
        host, guest = socket.socketpair()
        with host, guest:
            guest.sendall(state.greeting)
            now[0] += 0.25

            class Socket:
                def __getattr__(self, key):
                    return getattr(host, key)

                def sendall(self, data):
                    if data == wire.frame(b"G"):
                        events.append("go")
                        if not state.freeze:
                            state.counter += 1
                        identity = f"{state.counter:08x}-aaaa-4000-9000-bbbbbbbbbbbb\n".encode()
                        guest.sendall(wire.frame(b"1", identity) + wire.frame(b"R", bytes(4)))
                        now[0] += 0.05
                    else:
                        tag, channel, count = wire.HEADER.unpack_from(data)
                        assert (tag, channel) == (b"J", 0)
                        assert data[wire.HEADER.size + count:] == wire.frame(b"F")
                        job = json.loads(data[wire.HEADER.size:wire.HEADER.size + count])
                        assert job == {
                            "args": [], "env": {}, "roots": [], "file_target": None, "output": None,
                            "system_prompt": None, "prompt": '{"workload":"single-use"}', "timeout": 15,
                        }
                        events.append("assigned")
                        guest.sendall(wire.frame(b"A"))

            yield Socket()
            assert capacity.supervisor_fds()
            events.append("stopped")

    monkeypatch.setattr(check, "_guard_key_launch", lambda f: f)
    monkeypatch.setattr(check, "clock", lambda: now[0])
    patch_module_attribute(monkeypatch, wire, "time", "monotonic", lambda: now[0])
    monkeypatch.setattr(check, "_sample", lambda _: (7, now[0] / 10, 64.0))
    patch_module_attribute(monkeypatch, check, "select", "select", pause)
    monkeypatch.setattr(benchmark, "_single_launch", observe)
    monkeypatch.setattr(runner, "_boot", boot)
    return state


def test_alternating_pairs_and_all_discards_are_single_use(experiment, monkeypatch):
    monkeypatch.delenv(credentials.POLICY, raising=False)
    report = check._measure(experiment.machine, experiment.root, 2)
    assert report["confirmed_boots"] == 8
    assert report["assigned"] == report["distinct_boots_with_fresh_scratch"] == 4
    assert report["enabled"] is False and report["surviving_guest_groups"] == 0
    assert report["unused_discarded"] == ["cancelled", "policy", "expired", "image"]
    assigned = ["boot", "assigned", "go", "stopped", "reaped"]
    discarded = ["boot", "stopped", "reaped"]
    assert experiment.events == assigned * 4 + discarded * 4
    cold, idle = (report["metrics"][name] for name in ("cold", "idle"))
    assert cold["request_to_result_ms"]["median"] == 300
    assert idle["request_to_result_ms"]["median"] == 50
    assert idle["start_to_result_ms"]["median"] == 3300
    assert idle["sample_ms"]["median"] == 3000
    assert idle["idle_cpu_ms"]["median"] == 300
    assert idle["idle_rss_mib"]["median"] == 64
    assert not capacity.supervisor_fds() and credentials.POLICY not in os.environ
    public = json.dumps(report, allow_nan=False)
    assert not any(value in public for value in (str(experiment.root), "bbbbbbbb", "workload"))


@pytest.mark.parametrize("greeting", [wire.frame(b"V", wire.VERSION), wire.frame(b"X")])
def test_only_probe_hello_may_receive_a_fixture(experiment, greeting):
    experiment.greeting = greeting
    with pytest.raises(wire.ProtocolError):
        check._measure(experiment.machine, experiment.root, 1)
    assert experiment.events == ["boot"]
    assert not capacity.supervisor_fds()


def test_repeated_boot_identity_disqualifies_both_samples(experiment):
    experiment.freeze = True
    with pytest.raises(ValueError):
        check._measure(experiment.machine, experiment.root, 1)
    assert experiment.events.count("assigned") == 2
    assert not capacity.supervisor_fds()


@pytest.mark.parametrize("drift", ["kernel", "initrd", "tool", "agent-vm.json", "limit", "busy"])
def test_recheck_after_idle_precedes_any_job_bytes(monkeypatch, experiment, drift):
    calls = []
    fake_sample = check._sample

    def change(process):
        calls.append(process)
        if len(calls) == 2:
            assert experiment.events[-1] == "boot"
            if drift == "limit":
                monkeypatch.setattr(capacity, "limit", lambda: 2)
            elif drift == "busy":
                experiment.now[0] += check.MAX_IDLE
            else:
                (experiment.root / "probe" / drift).write_bytes(b"replacement")
        return fake_sample(process)

    monkeypatch.setattr(check, "_sample", change)
    with pytest.raises(ValueError):
        check._measure(experiment.machine, experiment.root, 1)
    assert experiment.events == ["boot", "assigned", "go", "stopped", "reaped", "boot"]
    assert not capacity.supervisor_fds()


@pytest.mark.parametrize("frame", [
    wire.frame(b"1", b"short"), wire.frame(b"1", b"x" * 37), wire.frame(b"2", b"x"),
    wire.frame(b"O", channel=1), wire.frame(b"R", bytes(4)),
    wire.frame(b"1", b"00000000-0000-0000-0000-000000000000\n"),
])
def test_no_channel_requests_logs_or_unvalidated_results(frame):
    a, b = socket.socketpair()
    with a, b, pytest.raises((wire.ProtocolError, ValueError)):
        b.sendall(frame)
        b.shutdown(socket.SHUT_WR)
        check._result(a, time.monotonic() + 2, set())


def test_expiry_and_second_assignment_are_refused():
    channel = Mock()
    with pytest.raises(TimeoutError):
        check._assigned(channel, time.monotonic() - 1, set(), {})
    with pytest.raises(ValueError):
        check._assigned(channel, time.monotonic() + 2, set(), {"assigned": 0.0})
    channel.sendall.assert_not_called()


def test_no_measurement_on_unverified_platform(monkeypatch):
    patch_module_attribute(monkeypatch, check, "sys", "platform", "darwin")
    run = Mock(side_effect=AssertionError)
    monkeypatch.setattr(benchmark, "_run_probe", run)
    assert check.run("a" * 40, 1, False, None) == {"status": "unavailable", "phase": "prerequisites"}
    run.assert_not_called()


@pytest.mark.parametrize("case", ["valid", "missing", "multiple", "wrong-group", "dead", "wrong-owner"])
def test_idle_sample_is_limited_to_one_live_child(monkeypatch, case):
    ids = {"missing": b"", "multiple": b"42 43"}.get(case, b"42")
    calls = []

    def child(argv, **options):
        calls.append(argv)
        assert options["timeout"] == 1
        return ids

    def stat_file(path):
        assert path == "/proc/42/stat"
        status = "Z" if case == "dead" else "S"
        owner = 14 if case == "wrong-owner" else 13
        data = [status, owner, *([0] * 9), 11, 22, *([0] * 8), 1024]
        return Mock(read_bytes=lambda: ("42 (qemu ) name) " + " ".join(map(str, data))).encode())

    patch_module_attribute(monkeypatch, check, "subprocess", "check_output", child)
    patch_module_attribute(monkeypatch, check, "os", "getpgid", lambda _: 14 if case == "wrong-group" else 13)
    patch_module_attribute(monkeypatch, check, "os", "sysconf", {"SC_CLK_TCK": 100, "SC_PAGE_SIZE": 4096}.__getitem__)
    monkeypatch.setattr(check, "Path", stat_file)
    process = Mock(pid=13, poll=lambda: None)
    if case == "valid":
        assert check._sample(process) == (42, 0.33, 4)
    else:
        with pytest.raises(ValueError):
            check._sample(process)
    assert calls == [["/usr/bin/ps", "--ppid", "13", "-o", "pid="]]


def test_unexpected_input_after_greeting_prevents_assignment(experiment, monkeypatch):
    # Model a readable socket before any assignment is permitted.
    patch_module_attribute(monkeypatch, check, "select", "select", lambda read, *args: (read, [], []))
    with pytest.raises(ValueError):
        check._measure(experiment.machine, experiment.root, 1)
    assert experiment.events == ["boot"]
    assert not capacity.supervisor_fds()


def test_deadline_includes_handshake(monkeypatch, experiment):
    monkeypatch.setattr(runner, "_BOOT_TIMEOUT_S", 0.1)
    with pytest.raises(TimeoutError):
        check._measure(experiment.machine, experiment.root, 1)
    assert experiment.events == ["boot"]
    assert not capacity.supervisor_fds()


@pytest.mark.parametrize("args", [(0, True, None), (31, True, None), (1, False, Path("tool"))])
def test_refuse_unsupported_requests(monkeypatch, args):
    patch_module_attribute(monkeypatch, check, "sys", "platform", "linux")
    monkeypatch.setattr(check, "Path", lambda _: Mock(is_file=lambda: True))
    measure = Mock(side_effect=AssertionError)
    monkeypatch.setattr(check, "_measure", measure)
    assert check.run("a" * 40, *args)["status"] == "refused"
    measure.assert_not_called()
