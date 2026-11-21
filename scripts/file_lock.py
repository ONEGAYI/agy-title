"""跨平台非阻塞文件锁。"""
from __future__ import annotations

import os
import sys

if sys.platform == "win32":
    import msvcrt

    def acquire(stream) -> None:
        stream.seek(0)
        if os.fstat(stream.fileno()).st_size == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError from exc

    def release(stream) -> None:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def acquire(stream) -> None:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release(stream) -> None:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
