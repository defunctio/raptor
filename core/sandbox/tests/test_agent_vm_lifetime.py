"""An abruptly lost supervisor must not leave a running guest behind."""

import os
import signal
import stat
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest

from core.sandbox.agent_vm import capacity, runner, supervise
from core.sandbox.agent_vm import protocol as wire
from core.testing.module_bindings import patch_module_attribute

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux parent-death signal")


@pytest.mark.parametrize(("fail", "parent"), [(38, 41), (1, 41), (0, 42), (0, 41)])
def test_bind_or_refuse_before_exec(monkeypatch, fail, parent):
    calls = []
    expected = [(38, 1, 0, 0, 0), (1, signal.SIGKILL, 0, 0, 0)]

    def arm(*args):
        calls.append(args)
        return -1 if args[0] == fail else 0

    def current_parent():
        assert calls == expected
        return parent

    patch_module_attribute(monkeypatch, supervise, "ctypes", "CDLL", lambda _: Mock(prctl=arm))
    patch_module_attribute(monkeypatch, supervise, "os", "getppid", current_parent)
    if fail or parent != 41:
        with pytest.raises(SystemExit, match="1"):
            supervise._bind_parent(41, sys.executable)
    else:
        supervise._bind_parent(41, sys.executable)
    assert calls == (expected[:1] if fail == 38 else expected)


@pytest.mark.parametrize("bits", [stat.S_ISGID, stat.S_ISUID, 0])
def test_privileged_exec_could_reset_the_signal(monkeypatch, bits):
    patch_module_attribute(monkeypatch, supervise, "os", "stat", lambda _: Mock(st_mode=bits))
    attrs = [] if bits else ["security.capability"]
    patch_module_attribute(monkeypatch, supervise, "os", "listxattr", lambda _: attrs)
    arm = Mock(side_effect=AssertionError)
    patch_module_attribute(monkeypatch, supervise, "ctypes", "CDLL", arm)
    with pytest.raises(SystemExit, match="1"):
        supervise._bind_parent(41, "stand-in")
    arm.assert_not_called()


def test_supervisor_loss_while_guest_ignores_eof(monkeypatch, vm_capacity):
    # The machine writes a ready byte only after exec. Its private channel
    # stays open in the worker so an EOF caused by the worker cannot help.
    machine = "import os, time; os.write(1, b'!'); time.sleep(12)"
    monkeypatch.setattr(runner, "_command", lambda _: [sys.executable, "-I", "-S", "-c", machine])
    launched = []

    def observe(*args, **kwargs):
        process = subprocess.Popen(*args, **kwargs)
        launched.append(process)
        return process

    patch_module_attribute(monkeypatch, runner, "subprocess", "Popen", observe)
    with capacity.reserve(time.monotonic() + 5):
        with pytest.raises(wire.ProtocolError, match="supervisor exited abnormally"):
            with runner._boot(None) as channel:
                channel.settimeout(5)
                assert channel.recv(1) == b"!"
                supervisor, = launched
                assert supervisor.poll() is None
                assert supervisor.pid == os.getpgid(supervisor.pid)
                supervisor.kill()
                assert supervisor.wait(timeout=3) == -signal.SIGKILL
                # No machine can retain the peer. A zombie has no open fds.
                channel.settimeout(3)
                assert channel.recv(1) == b""
        with pytest.raises(TimeoutError), capacity.reserve(time.monotonic() + 0.1):
            pytest.fail("the worker still owns the active slot")
    with capacity.reserve(time.monotonic() + 2) as recovered:
        assert recovered.slots == 1
