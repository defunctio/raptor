"""Exercise real advisory locks with synthetic resource limits and no hypervisor."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.config import RaptorConfig
from core.llm.dispatcher import spawn
from core.sandbox.agent_vm import capacity
from core.sandbox.agent_vm.cancellation import ReviewBatch
from core.sandbox.errors import SandboxSetupError


def _until(predicate):
    end = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < end
        time.sleep(0.005)


@pytest.mark.parametrize("cpus,ram,slots", [
    (2, 32768, 0), (32, 4607, 0), (3, 4608, 1), (16, 8191, 1), (5, 8192, 2), (8, 65536, 3),
])
def test_reserve_host_and_hypervisor_headroom(vm_capacity, monkeypatch, cpus, ram, slots):
    monkeypatch.setattr(capacity, "_resources", lambda: (cpus, ram))
    if not slots:
        with pytest.raises(SandboxSetupError, match="headroom"), capacity.reserve(time.monotonic() + 1):
            pytest.fail("impossible job queued")
        assert not vm_capacity.exists()
    else:
        assert capacity.limit() == slots


@pytest.mark.parametrize("value", ["", "0", "-1", "1.0", " 1", "257", "9" * 5000])
def test_worker_preserves_invalid_operator_limit(vm_capacity, monkeypatch, value):
    monkeypatch.setenv(capacity.MAX_GUESTS, value)
    assert RaptorConfig.llm_routing_env()[capacity.MAX_GUESTS] == value
    popen = Mock()
    monkeypatch.setattr(spawn, "subprocess", SimpleNamespace(Popen=popen))
    dispatcher = SimpleNamespace(allocate_worker=lambda **kw: ("unused", os.open(os.devnull, os.O_RDONLY)))
    spawn.spawn_worker(dispatcher, ["unused"], label="fixture", env={capacity.MAX_GUESTS: "256"})
    assert popen.call_args.kwargs["env"][capacity.MAX_GUESTS] == value
    with pytest.raises(SandboxSetupError, match=capacity.MAX_GUESTS):
        capacity.limit()


def test_cgroup_limits_include_nested_quotas_and_affinity(tmp_path, monkeypatch):
    group = tmp_path / "nested"
    group.mkdir()
    (tmp_path / "cpu.max").write_text("650000 100000")
    (group / "cpu.max").write_text("490000 100000")
    (tmp_path / "memory.max").write_text(str(8192 << 20))
    (group / "memory.max").write_text("max")
    membership = tmp_path / "membership"
    membership.write_text("0::/nested\n")
    monkeypatch.setattr(capacity, "_CGROUP", tmp_path)
    monkeypatch.setattr(capacity, "Path", lambda path: membership if path == "/proc/self/cgroup" else type(tmp_path)(path))
    monkeypatch.setattr(capacity, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(capacity, "os", SimpleNamespace(
        cpu_count=lambda: 64, sched_getaffinity=lambda pid: range(5),
        sysconf=lambda key: {"SC_PHYS_PAGES": 1 << 23, "SC_PAGE_SIZE": 4096}[key], environ={},
    ))
    assert capacity._resources() == (4, 8192)
    (group / "cpu.max").write_text("max 100000")
    assert capacity._resources() == (5, 8192)
    (tmp_path / "cpu.max").write_text("123 0")
    with pytest.raises(SandboxSetupError, match="determine"):
        capacity.limit()


def test_fifo_across_callers_and_head_cancellation(vm_capacity):
    batch = ReviewBatch()
    order = []

    def work(index, check=None):
        with capacity.reserve(time.monotonic() + 10, check) as reservation:
            order.append(index)
            return reservation.queue_seconds

    with ThreadPoolExecutor(max_workers=4) as pool:
        with capacity.reserve(time.monotonic() + 5):
            cancelled = pool.submit(work, -1, batch.check)
            _until(lambda: len(list(vm_capacity.glob("w-*"))) == 1)
            futures = []
            for i in range(3):
                futures.append(pool.submit(work, i))
                _until(lambda: len(list(vm_capacity.glob("w-*"))) == i + 2)
            batch.cancel(RuntimeError())
            with pytest.raises(CancelledError):
                cancelled.result(3)
            assert not order
        assert all(future.result(5) > 0 for future in futures)
    assert order == [0, 1, 2]


def test_parallel_callers_share_the_smaller_resource_limit(vm_capacity, monkeypatch):
    monkeypatch.setattr(capacity, "_resources", lambda: (16, 8192))
    lock = threading.Lock()
    count = peak = 0
    together = threading.Event()

    def work(index):
        nonlocal count, peak
        with capacity.reserve(time.monotonic() + 10) as reservation:
            with lock:
                count += 1
                peak = max(count, peak)
                if count == 2:
                    together.set()
            try:
                assert together.wait(3)
                time.sleep(0.02)
                assert reservation.slots == 2
            finally:
                with lock:
                    count -= 1
        return index

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert list(pool.map(work, range(18))) == list(range(18))
    assert peak == 2 and count == 0


def test_active_stricter_caller_and_last_descriptor_control_release(vm_capacity, monkeypatch):
    monkeypatch.setattr(capacity, "_resources", lambda: (8, 32768))
    monkeypatch.setenv(capacity.MAX_GUESTS, "1")
    with ExitStack() as supervisor:
        with pytest.raises(KeyboardInterrupt), capacity.reserve(time.monotonic() + 1):
            descriptor, = capacity.supervisor_fds()
            supervisor.callback(os.close, os.dup(descriptor))
            raise KeyboardInterrupt
        assert not capacity.supervisor_fds()
        monkeypatch.setenv(capacity.MAX_GUESTS, "3")
        with pytest.raises(TimeoutError), capacity.reserve(time.monotonic() + 0.1):
            pytest.fail("the supervisor still owns the slot")
    with capacity.reserve(time.monotonic() + 2) as slot:
        assert slot.slots == 3
        assert not list(vm_capacity.glob("w-*"))


@contextmanager
def _unrelated_fork():
    """Keep an inert non-exec child alive until the caller has reused the slot."""
    read, write = os.pipe()
    child = None
    try:
        child = os.fork()
        if child == 0:
            try:
                os.close(write)
                os.read(read, 1)
                os._exit(int(bool(capacity.supervisor_fds())))
            except BaseException:
                os._exit(2)
        yield
    finally:
        os.close(read)
        os.close(write)
        if child:
            assert os.waitpid(child, 0) == (child, 0)


def test_capacity_import_during_fork_preparation_does_not_abort_child(tmp_path):
    # CPython can run newly registered after-hooks without their before-hook
    # on this first fork. Use a clean interpreter to exercise both orders.
    script = """
import logging, os, sys
sys.path.insert(0, os.getcwd())
errors = []
sys.unraisablehook = errors.append

def load_capacity():
    import core.sandbox.agent_vm.capacity

os.register_at_fork(before=load_capacity)
for _ in range(2):
    pid = os.fork()
    if not pid:
        os._exit(int(bool(errors)))
    assert os.waitpid(pid, 0) == (pid, 0)
    assert not errors and "core.sandbox.agent_vm.capacity" in sys.modules
"""
    root = Path(__file__).resolve().parents[3]
    subprocess.run([sys.executable, "-I", "-B", "-c", script], check=True, timeout=20,
                   cwd=root, env={"HOME": str(tmp_path), "PATH": os.defpath, "RAPTOR_DIR": str(root)})


def test_parent_hook_recovers_only_its_own_interrupted_acquire(monkeypatch):
    lock = type(capacity._fork_lock)()

    def interrupted_acquire():
        lock.acquire()
        raise KeyboardInterrupt

    monkeypatch.setattr(capacity, "_fork_lock", SimpleNamespace(acquire=interrupted_acquire, release=lock.release))
    with pytest.raises(KeyboardInterrupt):
        capacity._before_fork()

    with ThreadPoolExecutor(max_workers=1) as pool:
        # A parent hook without a matching before-hook cannot release our lock.
        pool.submit(capacity._after_fork_parent).result(3)
        assert not pool.submit(lock.acquire, False).result(3)
        capacity._after_fork_parent()
        assert pool.submit(lock.acquire, False).result(3)
        pool.submit(lock.release).result(3)


def test_unrelated_fork_does_not_retain_a_completed_slot(vm_capacity):
    with ExitStack() as children:
        with capacity.reserve(time.monotonic() + 2):
            children.enter_context(_unrelated_fork())
            with pytest.raises(TimeoutError), capacity.reserve(time.monotonic() + 0.1):
                pytest.fail("the child unlocked the parent's active reservation")
        with capacity.reserve(time.monotonic() + 2):
            assert not list(vm_capacity.glob("w-*"))


def test_unrelated_fork_does_not_keep_cancelled_head_in_queue(vm_capacity):
    batch = ReviewBatch()
    with ExitStack() as children, ExitStack() as active:
        active.enter_context(capacity.reserve(time.monotonic() + 2))

        def check():
            if list(vm_capacity.glob("w-*")):
                # Isolate the waiting ticket. The child inherits no active slot.
                active.close()
                children.enter_context(_unrelated_fork())
                batch.cancel(RuntimeError())
            batch.check()

        with pytest.raises(CancelledError), capacity.reserve(time.monotonic() + 2, check):
            pytest.fail("cancelled request admitted")
        with capacity.reserve(time.monotonic() + 2):
            assert not list(vm_capacity.glob("w-*"))


def test_supervisor_explicit_exec_copy_keeps_slot_until_exit(vm_capacity):
    with ExitStack() as children:
        with capacity.reserve(time.monotonic() + 2):
            child = children.enter_context(subprocess.Popen(
                [sys.executable, "-I", "-S", "-B", "-c", "import os; os.read(0, 1)"],
                stdin=subprocess.PIPE, pass_fds=capacity.supervisor_fds(), env={},
            ))
        with pytest.raises(TimeoutError), capacity.reserve(time.monotonic() + 0.1):
            pytest.fail("released the supervisor's lease early")
    assert child.returncode == 0
    with capacity.reserve(time.monotonic() + 2):
        assert not list(vm_capacity.glob("w-*"))


@pytest.mark.parametrize("change", ["cpu", "operator", "impossible"])
def test_limits_are_rechecked_before_promoting_head(vm_capacity, monkeypatch, change):
    monkeypatch.setattr(capacity, "_resources", lambda: (5, 8192))
    with ExitStack() as first, ExitStack() as second:
        for owner in first, second:
            owner.enter_context(capacity.reserve(time.monotonic() + 2))

        def release_one(_):
            assert list(vm_capacity.glob("w-*-2"))
            if len(list(vm_capacity.glob("a-*"))) == 2:
                if change == "operator":
                    monkeypatch.setenv(capacity.MAX_GUESTS, "1")
                elif change == "cpu":
                    monkeypatch.setattr(capacity, "_resources", lambda: (4, 8192))
                else:
                    monkeypatch.setattr(capacity, "_resources", lambda: (5, 4096))
                second.close()
            else:
                first.close()

        monkeypatch.setattr(capacity, "time", SimpleNamespace(monotonic=time.monotonic, sleep=release_one))
        if change == "impossible":
            with pytest.raises(SandboxSetupError, match="headroom"), capacity.reserve(time.monotonic() + 2):
                pytest.fail("insufficient memory")
        else:
            with capacity.reserve(time.monotonic() + 2) as admitted:
                assert admitted.slots == 1
                assert [p.name for p in vm_capacity.glob("a-*")] == ["a-3-1"]


def test_queue_bound_and_gate_contention_obey_deadline(vm_capacity, monkeypatch):
    monkeypatch.setattr(capacity, "_MAX_WAITING", 0)
    with pytest.raises(SandboxSetupError, match="queue full"), capacity.reserve(time.monotonic() + 2):
        pytest.fail("queue limit ignored")
    with (vm_capacity / "gate").open("rb") as gate:
        assert capacity._lock(gate.fileno())
        with pytest.raises(TimeoutError), capacity.reserve(time.monotonic() + 0.1):
            pytest.fail("gate timeout ignored")


@pytest.mark.parametrize("kind", ["directory", "mode", "gate", "link", "contents", "unexpected"])
def test_unsafe_queue_fails_closed(vm_capacity, kind, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("unchanged")
    if kind == "directory":
        vm_capacity.symlink_to(tmp_path)
    else:
        vm_capacity.mkdir(mode=0o700)
        if kind == "mode":
            vm_capacity.chmod(0o755)
        elif kind == "gate":
            (vm_capacity / "gate").symlink_to(outside)
        elif kind == "link":
            (vm_capacity / "w-1-1").hardlink_to(outside)
        elif kind == "contents":
            (vm_capacity / "w-1-1").write_text("unexpected")
        else:
            (vm_capacity / "other").touch()
    with pytest.raises(SandboxSetupError), capacity.reserve(time.monotonic() + 2):
        pytest.fail("invalid marker admitted")
    assert outside.read_text() == "unchanged"
