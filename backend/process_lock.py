from __future__ import annotations

import errno
import os
from pathlib import Path
import re
from typing import TextIO


_PID_PATTERN = re.compile(r"[1-9][0-9]{0,19}")
_WINDOWS_LOCK_OFFSET = 64


class BackendAlreadyRunningError(RuntimeError):
    pass


class BackendProcessLock:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._file: TextIO | None = None

    def acquire(self) -> None:
        if self._file is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = self.path.open("a+", encoding="ascii")
        try:
            self._lock(lock_file)
        except OSError as error:
            if error.errno not in {errno.EACCES, errno.EAGAIN}:
                lock_file.close()
                raise
            owner_pid = self._read_owner_pid(lock_file)
            lock_file.close()
            owner_suffix = f" (pid {owner_pid})" if owner_pid is not None else ""
            raise BackendAlreadyRunningError(
                f"another backend instance is already running{owner_suffix}"
            ) from None

        try:
            lock_file.seek(0)
            lock_file.truncate()
            lock_file.write(f"{os.getpid()}\n")
            lock_file.flush()
        except BaseException:
            try:
                self._unlock(lock_file)
            finally:
                lock_file.close()
            raise
        self._file = lock_file

    def release(self) -> None:
        lock_file = self._file
        if lock_file is None:
            return
        self._file = None
        try:
            self._unlock(lock_file)
        finally:
            lock_file.close()

    def __enter__(self) -> "BackendProcessLock":
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: object,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        _ = exc_type, exc, traceback
        self.release()

    @staticmethod
    def _lock(lock_file: TextIO) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(lock_file.fileno(), _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            return
        import fcntl

        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _unlock(lock_file: TextIO) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(lock_file.fileno(), _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            return
        import fcntl

        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _read_owner_pid(lock_file: TextIO) -> int | None:
        try:
            os.lseek(lock_file.fileno(), 0, os.SEEK_SET)
            raw = os.read(lock_file.fileno(), _WINDOWS_LOCK_OFFSET)
            value = raw.decode("ascii", errors="ignore").strip()
        except OSError:
            return None
        if _PID_PATTERN.fullmatch(value) is None:
            return None
        return int(value)
