"""Nonblocking process lock. Closing the handle releases it on both platforms."""
import errno
import os


def try_lock(handle):
    if os.name == "nt":
        import msvcrt
        # Lock a byte beyond the PID text so other processes can still read it.
        os.lseek(handle.fileno(), 128, os.SEEK_SET)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            return False
    else:
        import fcntl
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True
