import ctypes
import fcntl
import os
import signal
import sys
import termios


def _arm_parent_death() -> bool:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    libc = ctypes.CDLL(None)
    return libc.prctl(1, int(signal.SIGTERM), 0, 0, 0) == 0  # PR_SET_PDEATHSIG


def launch(owner_pid: int, owner_tid: int, gate: int, argv: list[str], *,
           controlling_tty: bool = False) -> int:
    if not _arm_parent_death():
        return 127
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    if os.getppid() != owner_pid or not os.path.isdir(f"/proc/{owner_pid}/task/{owner_tid}"):
        return 127
    # EOF means cancellation or controller death before handing off ownership.
    if os.read(gate, 1) != b"1":
        return 127
    os.close(gate)
    if controlling_tty:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    os.execvp(argv[0], argv)
    return 127


if __name__ == "__main__":
    try:
        args = sys.argv[4:]
        tty = args[:1] == ["--controlling-tty"]
        sys.exit(launch(int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]),
                        args[1:] if tty else args, controlling_tty=tty))
    except OSError:
        sys.exit(127)
