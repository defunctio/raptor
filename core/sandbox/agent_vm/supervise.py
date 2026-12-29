"""Host-only QEMU owner. Executed by an isolated Python interpreter.

The worker holds the write end of a private pipe. Normal teardown and
SIGKILL both close it, even when the guest has not booted or stops responding.
This process lives outside the worker's process group so it can still reap
the hypervisor after a phase timeout. There are no job bytes on the pipe.
"""

import os
import select
import subprocess
import sys


def supervise(owner: int, command: list[str]) -> None:
    if os.getppid() != owner:
        return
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
    supervise(int(sys.argv[1]), sys.argv[2:])
