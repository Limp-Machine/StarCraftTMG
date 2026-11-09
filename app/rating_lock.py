"""Serialize rating writes across threads and workers on the same host."""
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
import os
import threading
import time

_thread_lock = threading.RLock()
_local = threading.local()


@contextmanager
def rating_write_lock():
    with _thread_lock:
        if getattr(_local, 'held', False):
            yield
            return
        path = Path(os.getenv('APP_RATING_WRITE_LOCK_PATH') or
                    Path(__file__).resolve().parent / '.cache' / 'rating-write.lock')
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a+b') as handle:
            if os.name == 'nt':
                import msvcrt
                if path.stat().st_size == 0:
                    handle.write(b'0')
                    handle.flush()
                def acquire():
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                def release():
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                def acquire():
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                def release():
                    fcntl.flock(handle, fcntl.LOCK_UN)
            deadline = time.monotonic() + 30
            while True:
                try:
                    acquire()
                    break
                except (BlockingIOError, OSError):
                    if time.monotonic() >= deadline:
                        raise RuntimeError('Ratings are being updated. Please try again shortly.') from None
                    time.sleep(0.05)
            _local.held = True
            try:
                yield
            finally:
                _local.held = False
                release()


def rating_write_locked(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        with rating_write_lock():
            return func(*args, **kwargs)
    return wrapped
