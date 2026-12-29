#  Project:      dfe-docker
#  File:         scripts/_stack_lock.py
#  Purpose:      One advisory lock that serialises everything which takes the stack down
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The checkout's stack lock, shared by ``make ci``, ``make demo``, ``make proof`` and the daemon updater.

``make proof`` tears the standing stack down and rebuilds it per e2e test, and an
update tick runs ``make ci``, whose ``down`` removes the stack the proof is
testing. Each takes this lock for its whole run, so only one of them touches the
stack at a time.

The lock is ``flock(2)`` on a file in the checkout. The kernel drops it when the
descriptor closes, so it never stays stuck and needs no PID bookkeeping. The
command this module runs inherits the descriptor, so killing the wrapper frees
nothing while that command is still changing the stack.

Linux and macOS only (``fcntl``); the callers already are.
"""

import contextlib
import fcntl
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

LOCK_FILENAME = ".dfe-stack.lock"
# Set while the lock is held, so the holder's own `make ci` does not ask for it again
HELD_ENV = "DFE_STACK_LOCK_HELD"


@contextlib.contextmanager
def stack_lock(*, directory: Path, inherit: bool = False) -> Iterator[bool]:
    """Hold the checkout's stack lock; yield False at once when someone else does.

    The file opens read-only (creating it when absent): ``flock`` needs no write
    access, so a user who cannot write a lock file another user created can still
    take the lock.

    Args:
        directory: The dfe-docker checkout the lock file lives in.
        inherit: Let a child run with ``close_fds=False`` hold the lock too.

    Yields:
        True while this process holds the lock, False when another holder has it.
    """
    descriptor = os.open(directory / LOCK_FILENAME, os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        os.set_inheritable(descriptor, inherit)
        before = os.environ.get(HELD_ENV)
        os.environ[HELD_ENV] = "1"
        try:
            yield True
        finally:
            if before is None:
                os.environ.pop(HELD_ENV, None)
            else:
                os.environ[HELD_ENV] = before
    finally:
        os.close(descriptor)


def main() -> int:
    """Run the command in the arguments under the checkout's stack lock."""
    checkout = Path(__file__).resolve().parent.parent
    with stack_lock(directory=checkout, inherit=True) as held:
        if not (held):
            print(
                f"error: a proof, an update, `make demo` or another `make ci` holds {LOCK_FILENAME}, so nothing was run",
                file=sys.stderr,
            )
            return 1
        # Ctrl-C reaches the command too, and the lock is held until it has stopped
        signal.signal(signal.SIGINT, lambda *_: None)
        return subprocess.run(sys.argv[1:], check=False, close_fds=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
