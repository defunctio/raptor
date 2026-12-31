"""Host-only QEMU owner. Executed by an isolated Python interpreter.

The worker holds the write end of a private pipe. Normal teardown and
SIGKILL both close it, even when the guest has not booted or stops responding.
This process lives outside the worker's process group so it can still reap
the hypervisor after a phase timeout. There are no job bytes on the pipe.
"""

import ctypes
import os
import select
import signal
import stat
import subprocess
import sys


def unprivileged_binary(binary: str) -> bool:
    """A privileged Linux exec can clear the parent-death signal."""
    try:
        return (not os.stat(binary).st_mode & (stat.S_ISUID | stat.S_ISGID)
                and hasattr(os, "listxattr")
                and "security.capability" not in os.listxattr(binary))
    except OSError:
        return False


def _bind_parent(supervisor: int, binary: str) -> None:
    """Ask Linux to stop the machine if its supervisor disappears."""
    # Recheck immediately before exec even when discovery already succeeded.
    if not unprivileged_binary(binary):
        raise SystemExit(1)
    # Run in a fresh interpreter, never a preexec_fn in a threaded worker.
    # Check parentage *after* arming the signal to cover death before prctl.
    pr_set_no_new_privs, pr_set_pdeathsig = 38, 1
    libc = ctypes.CDLL(None)
    if (libc.prctl(pr_set_no_new_privs, 1, 0, 0, 0) != 0
            or libc.prctl(pr_set_pdeathsig, int(signal.SIGKILL), 0, 0, 0) != 0
            or os.getppid() != supervisor):
        raise SystemExit(1)


def supervise(owner: int, command: list[str]) -> None:
    if os.getppid() != owner:
        return
    if sys.platform == "linux":
        command = [sys.executable, "-I", "-S", "-B", __file__, "--bound", str(os.getpid()), *command]
    # fd 1 is the bidirectional VM channel. Only QEMU may retain it. Giving
    # QEMU the channel as both standard streams also closes its pipe reader.
    with subprocess.Popen(command, stdin=1, stdout=1, close_fds=True) as machine:
        try:
            os.close(1)
            while os.getppid() == owner and machine.poll() is None:
                # Recheck parentage in case another worker thread forked
                # with a duplicate writer still open at the time of death.
                if select.select([0], [], [], 0.25)[0]:
                    break
        finally:
            machine.kill()
            # Popen.__exit__ waits for the process, including on interruption.


if __name__ == "__main__":
    if sys.argv[1] == "--bound":
        _bind_parent(int(sys.argv[2]), sys.argv[3])
        # Restore the default disposition that Popen provides to QEMU.
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
        os.execv(sys.argv[3], sys.argv[3:])
    else:
        supervise(int(sys.argv[1]), sys.argv[2:])
