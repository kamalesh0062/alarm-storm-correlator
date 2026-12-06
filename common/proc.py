"""Cross-platform process helpers: a safe "is this process alive?" check and an exclusive
inter-process lock file.

Why not ``os.kill(pid, 0)``? On POSIX it only checks the process, but on Windows any signal
other than CTRL_C_EVENT / CTRL_BREAK_EVENT makes Python call TerminateProcess - so the
"check" would kill the process it is checking.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional


def pid_alive(pid: int) -> bool:
    """True if a process with this id is running (never signals or harms it)."""
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - exercised on Windows only
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION, STILL_ACTIVE = 0x1000, 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # exists, owned by someone else
        return True
    return True


class LockBusy(RuntimeError):
    """Another process holds the lock."""


class FileLock:
    """Exclusive lock between processes, held by creating a file atomically (O_EXCL).

    A lock left behind by a crashed process (its pid is dead, or it is older than ``stale_s``)
    is taken over. ``timeout_s`` waits for a busy lock; 0 fails immediately with LockBusy.
    """

    def __init__(self, path: Path, timeout_s: float = 30.0, stale_s: float = 900.0, poll_s: float = 0.25) -> None:
        self.path = Path(path)
        self.timeout_s, self.stale_s, self.poll_s = timeout_s, stale_s, poll_s
        self._held = False

    def _owner(self) -> Optional[dict]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except (OSError, json.JSONDecodeError):
            return None

    def _is_stale(self) -> bool:
        owner = self._owner()
        if not owner or "pid" not in owner:
            # Empty or partial file: another worker has just created it and not yet written its pid
            # (O_EXCL create and the write are two steps). Judge by age, never by the missing pid,
            # otherwise a live lock is deleted and two workers process the same alarms.
            try:
                return time.time() - self.path.stat().st_mtime > 5
            except FileNotFoundError:
                return True
        return (not pid_alive(int(owner.get("pid", -1)))) or (time.time() - float(owner.get("ts", 0)) > self.stale_s)

    def acquire(self) -> "FileLock":
        deadline = time.time() + self.timeout_s
        self.path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump({"pid": os.getpid(), "ts": time.time()}, fh)
                self._held = True
                return self
            except FileExistsError:
                if self._is_stale():
                    try:
                        self.path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                if time.time() >= deadline:
                    owner = self._owner() or {}
                    raise LockBusy(f"{self.path.name} is held by process {owner.get('pid', '?')}")
                time.sleep(self.poll_s)

    def release(self) -> None:
        if self._held:
            try:
                owner = self._owner() or {}
                if owner.get("pid") == os.getpid():
                    self.path.unlink()
            except FileNotFoundError:
                pass
            self._held = False

    def __enter__(self) -> "FileLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()
