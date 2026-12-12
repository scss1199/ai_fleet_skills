"""Shared-read / atomic-write helpers for tray state files (2026-11-25 write-conflict fix).

Why: os.replace(tmp, dst) on Windows fails with WinError 5 while ANY process holds dst open
without FILE_SHARE_DELETE, and Python's built-in open() never passes that flag. Every tray
reader of a hot state file (hw_csv_logger.json every 10 s, load_grant.learned.json) therefore
blocked the writer: hw_csv_logger logged "state: write FAIL PermissionError" 13x on 11-24/25
and load_grant skipped learned rows at 06:51 and 08:10 even with a 1.5 s retry.

Fix at both ends:
  * readers open with FILE_SHARE_READ|WRITE|DELETE, so a reader never blocks a replace;
  * writers use a per-process tmp name (two writers never share one tmp) and retry the
    replace with bounded backoff for readers outside the tray that still use plain open().
Non-Windows or any ctypes failure falls back to plain open() (fail-open, same bytes).
"""
from __future__ import annotations

import json
import os
import threading
import time

from safety_policy import quarantine_file

_GENERIC_READ = 0x80000000
_SHARE_ALL = 0x1 | 0x2 | 0x4          # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
_OPEN_EXISTING = 3
_ATTR_NORMAL = 0x80
_INVALID = -1
REPLACE_TRIES = 8                      # 0.05 * (2**8 - 1) ~= 12.8 s worst case, normally first try


def _open_shared_fd(path: str) -> int | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        h = k32.CreateFileW(str(path), _GENERIC_READ, _SHARE_ALL, None, _OPEN_EXISTING, _ATTR_NORMAL, None)
        if h is None or h == ctypes.c_void_p(_INVALID).value:
            err = ctypes.get_last_error()
            raise FileNotFoundError(err, "CreateFileW failed", path) if err in (2, 3) else OSError(
                err, "CreateFileW failed", path)
        return msvcrt.open_osfhandle(h, os.O_RDONLY)
    except OSError:
        raise
    except Exception:  # noqa: BLE001 - ctypes unavailable: fall back to plain open()
        return None


def read_text_shared(path: str, encoding: str = "utf-8") -> str:
    """Read a file without blocking a concurrent os.replace onto it."""
    fd = _open_shared_fd(path)
    if fd is None:
        with open(path, encoding=encoding) as fh:
            return fh.read()
    with os.fdopen(fd, "r", encoding=encoding) as fh:
        return fh.read()


def read_json_shared(path: str, encoding: str = "utf-8-sig") -> dict:
    """JSON dict from path; {} on missing/corrupt/non-dict (same contract as the tray's _read_json)."""
    try:
        doc = json.loads(read_text_shared(path, encoding=encoding))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _posix_replace(tmp: str, dst: str) -> bool:
    """Rename tmp over dst with FILE_RENAME_FLAG_POSIX_SEMANTICS (Win10 1607+ NTFS): succeeds while
    readers hold dst open with FILE_SHARE_DELETE (they keep the old bytes). False = not available."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k32.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        DELETE = 0x00010000
        h = k32.CreateFileW(str(tmp), DELETE, _SHARE_ALL, None, _OPEN_EXISTING, _ATTR_NORMAL, None)
        if h is None or h == ctypes.c_void_p(_INVALID).value:
            return False
        try:
            name = os.path.abspath(dst)
            n = len(name)

            class FILE_RENAME_INFO(ctypes.Structure):
                _fields_ = [("Flags", wintypes.DWORD), ("RootDirectory", wintypes.HANDLE),
                            ("FileNameLength", wintypes.DWORD), ("FileName", ctypes.c_wchar * (n + 1))]

            info = FILE_RENAME_INFO(0x1 | 0x2, None, n * 2, name)   # REPLACE_IF_EXISTS | POSIX_SEMANTICS
            return bool(k32.SetFileInformationByHandle(h, 22, ctypes.byref(info), ctypes.sizeof(info)))
        finally:                                                     # 22 = FileRenameInfoEx
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001 - fall back to os.replace
        return False


def replace_retry(tmp: str, dst: str, tries: int = REPLACE_TRIES) -> None:
    for i in range(tries):
        try:
            if _posix_replace(tmp, dst):
                return
            os.replace(tmp, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.05 * (2 ** i))


def tmp_name(path: str) -> str:
    return f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"


def write_json_atomic(path: str, doc, *, fsync: bool = False, indent: int | None = None,
                      ensure_ascii: bool = True) -> None:
    """Write doc to path via a per-process tmp + retried replace; the tmp never survives a failure."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = tmp_name(path)
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=ensure_ascii, indent=indent)
            if fsync:
                fh.flush()
                os.fsync(fh.fileno())
        replace_retry(tmp, path)
    finally:
        try:
            quarantine_file(tmp, root=os.path.dirname(os.path.abspath(tmp)))
        except OSError:
            pass


_GATE: dict[str, tuple[object, float]] = {}   # abspath -> (signature of the last real write, monotonic time of it)


def write_json_gated(path: str, doc, *, min_interval_s: float, sig=None, now: float | None = None,
                     force: bool = False, **kw) -> bool:
    """write_json_atomic that skips a write nothing could notice (opt-in, 2026-11-30 SSD wear).

    Skips only when ALL hold: the last real write of this path by this process had the same `sig` (default: doc itself;
    pass a sig that leaves out fields no reader uses, e.g. its own timestamp), that write is younger than
    `min_interval_s` (callers pass staleness_threshold / 3, so a reader's freshness check never sees an age
    over a third of its limit more than today), and the file still exists. The signature lives in this process's
    memory; the file is never read back. Returns True when it wrote."""
    key = os.path.abspath(path)
    t = time.monotonic() if now is None else now
    s = json.dumps(doc if sig is None else sig, sort_keys=True, default=str)
    last = _GATE.get(key)
    if not force and last and last[0] == s and 0 <= t - last[1] < min_interval_s and os.path.exists(path):
        return False
    write_json_atomic(path, doc, **kw)
    _GATE[key] = (s, t)
    return True


def gate_forget(path: str) -> None:
    """Drop the remembered signature of path: call after any other write of it, so the next gated call writes."""
    _GATE.pop(os.path.abspath(path), None)
