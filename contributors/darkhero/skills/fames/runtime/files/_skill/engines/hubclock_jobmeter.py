#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# token-class: ZT
r"""hubclock_jobmeter.py -- per-run resource accounting for HubClock riders through a Windows Job Object.

WHY: `_proc_times()` in hubclock.py reads only the rider's OWN process. Most riders are thin launchers (a python
script that starts git, node, ffmpeg, another python ...), so the CPU, memory and I/O a run really costs sits in
children it cannot see. A job object accounts for the whole tree the kernel puts in it: every process the rider
starts after open_meter() joins the same job.

CONTRACT (operator 2026-10-28, HubClock telemetry):
  open_meter(popen)  -> job handle | None   right after Popen: CreateJobObjectW + AssignProcessToJobObject
  read_meter(handle) -> dict                cpu_tree_s, procs, io_read_mb, io_write_mb, peak_mb ({} on failure)
  close_meter(handle)                       CloseHandle; never raises
  sample_writers(handle, state)             called from HubClock's own reap poll: which process of the tree wrote most
  top_writer(state) -> dict | None          {name, cmd (redacted, first 80 chars), mb}; closes the sampler's handles

The job only COUNTS. No kill-on-close and no restricting limit: the one flag set is JOB_OBJECT_LIMIT_BREAKAWAY_OK,
a permission that keeps CREATE_BREAKAWAY_FROM_JOB working for a rider the way it did outside the job (an
accounting job without it would make such a CreateProcess fail with ACCESS_DENIED). If that flag cannot be set the
job is dropped and the rider runs unmetered. A rider already inside a job (the daemon's own) nests (Windows 8+).
Every function is fail-open: an exception, a non-Windows host or a dead process gives None / {} and HubClock
dispatches and reaps exactly as without this module.
"""
from __future__ import annotations

import os
import re

_JOB_BASIC_AND_IO = 8        # JobObjectBasicAndIoAccountingInformation
_JOB_EXTENDED_LIMIT = 9      # JobObjectExtendedLimitInformation
_LIMIT_BREAKAWAY_OK = 0x00000800
_MB = 1024.0 * 1024.0
_API = {}
_JOB_PID_LIST = 3            # JobObjectBasicProcessIdList
_PID_SLOTS = 512             # a longer tree is listed partly (the call then fails with ERROR_MORE_DATA but fills the list)
_QUERY_LIMITED = 0x1000      # PROCESS_QUERY_LIMITED_INFORMATION
_STILL_ACTIVE = 259
CMD_CHARS = 80
_SECRET_ARG = re.compile(r"(?i)((?:token|key|secret|passw(?:or)?d|pwd|cookie|authorization|bearer|credential|session|sig)"
                         r"[\w-]*[\"']?(?:\s*[=:]\s*|\s+)[\"']?)(?:(?:bearer|basic)\s+)?[^\s\"'&;]+")
_URL_TAIL = re.compile(r"(https?://)(?:[^\s/@\"']+@)?([^\s?#\"']*)[?#][^\s\"']*|(https?://)[^\s/@\"']+@")
_OPAQUE = re.compile(r"(?<![A-Za-z0-9+_=-])(?=[A-Za-z0-9+_=-]*\d)(?=[A-Za-z0-9+_=-]*[A-Za-z])[A-Za-z0-9+_=-]{20,}")


def _api():
    """(kernel32, structs) on a PRIVATE WinDLL instance, so the argtypes set here never leak into other code that
    shares ctypes.windll.kernel32 in the same process."""
    if _API:
        return _API["k"], _API["s"]
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    k.AssignProcessToJobObject.restype = wintypes.BOOL
    k.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.POINTER(wintypes.DWORD))
    k.QueryInformationJobObject.restype = wintypes.BOOL
    k.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    k.SetInformationJobObject.restype = wintypes.BOOL
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    k.CloseHandle.restype = wintypes.BOOL

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class BasicAccounting(ctypes.Structure):
        _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                    ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                    ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]

    class BasicAndIo(ctypes.Structure):
        _fields_ = [("BasicInfo", BasicAccounting), ("IoInfo", IoCounters)]

    class BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class ExtendedLimit(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimit), ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    _API["s"] = {"BasicAndIo": BasicAndIo, "ExtendedLimit": ExtendedLimit}
    _API["k"] = k
    return k, _API["s"]


def open_meter(popen):
    """Put a just-started Popen child in a fresh accounting job. Returns the job handle (int) or None."""
    if os.name != "nt" or popen is None:
        return None
    job = None
    try:
        handle = getattr(popen, "_handle", None)
        if handle is None:
            return None
        import ctypes

        k, s = _api()
        job = k.CreateJobObjectW(None, None)
        if not job:
            return None
        ext = s["ExtendedLimit"]()
        ext.BasicLimitInformation.LimitFlags = _LIMIT_BREAKAWAY_OK
        if not k.SetInformationJobObject(job, _JOB_EXTENDED_LIMIT, ctypes.byref(ext), ctypes.sizeof(ext)):
            k.CloseHandle(job)
            return None
        if not k.AssignProcessToJobObject(job, int(handle)):
            k.CloseHandle(job)
            return None
        return int(job)
    except Exception:  # noqa: BLE001 -- telemetry must never stop a dispatch
        if job:
            try:
                _api()[0].CloseHandle(job)
            except Exception:  # noqa: BLE001
                pass
        return None


def read_meter(handle):
    """Whole-tree totals of the job: cpu_tree_s, procs, io_read_mb, io_write_mb, peak_mb. {} on any failure."""
    if os.name != "nt" or not handle:
        return {}
    try:
        import ctypes

        k, s = _api()
        acct = s["BasicAndIo"]()
        if not k.QueryInformationJobObject(handle, _JOB_BASIC_AND_IO, ctypes.byref(acct), ctypes.sizeof(acct), None):
            return {}
        basic, io = acct.BasicInfo, acct.IoInfo
        out = {"cpu_tree_s": round((basic.TotalUserTime + basic.TotalKernelTime) / 1e7, 3),
               "procs": int(basic.TotalProcesses),
               "io_read_mb": round(io.ReadTransferCount / _MB, 3),
               "io_write_mb": round(io.WriteTransferCount / _MB, 3)}
        ext = s["ExtendedLimit"]()
        if k.QueryInformationJobObject(handle, _JOB_EXTENDED_LIMIT, ctypes.byref(ext), ctypes.sizeof(ext), None):
            out["peak_mb"] = round(ext.PeakJobMemoryUsed / _MB, 1)
        return out
    except Exception:  # noqa: BLE001
        return {}


def redact_cmd(text):
    """A command line safe for the run ledger: URL credentials and queries, secret-named values and any long opaque
    string are masked BEFORE the cut to CMD_CHARS (a cut first could leave half a token that no pattern matches)."""
    text = " ".join(str(text or "").split())
    text = _URL_TAIL.sub(lambda m: (m.group(1) + m.group(2) + "?<redacted>") if m.group(1) else m.group(3), text)
    text = _SECRET_ARG.sub(lambda m: m.group(1) + "<redacted>", text)
    return _OPAQUE.sub("<redacted>", text)[:CMD_CHARS]


def _describe(pid):
    """(name, redacted command line) through psutil (reads the process itself; no WMI). Empty when it is gone."""
    try:
        import psutil

        proc = psutil.Process(pid)
        with proc.oneshot():
            return proc.name(), redact_cmd(" ".join(proc.cmdline()))
    except Exception:  # noqa: BLE001
        return "", ""


def _writer_api():
    k, s = _api()
    if "PidList" not in s:
        import ctypes
        from ctypes import wintypes

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in ("r_ops", "w_ops", "o_ops", "r_bytes", "w_bytes", "o_bytes")]

        class PidList(ctypes.Structure):
            _fields_ = [("assigned", wintypes.DWORD), ("listed", wintypes.DWORD), ("pids", ctypes.c_size_t * _PID_SLOTS)]

        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.OpenProcess.restype = wintypes.HANDLE
        k.GetProcessIoCounters.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
        k.GetProcessIoCounters.restype = wintypes.BOOL
        k.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k.GetExitCodeProcess.restype = wintypes.BOOL
        s.update(IoCounters=IoCounters, PidList=PidList)
    return k, s


def _read_writer(k, s, state, pid):
    """Refresh one tracked process; keep it as the best when it has written more. An exited one is closed."""
    import ctypes
    from ctypes import wintypes

    row = state["live"][pid]
    code = wintypes.DWORD()
    exited = bool(k.GetExitCodeProcess(row["h"], ctypes.byref(code))) and code.value != _STILL_ACTIVE
    io = s["IoCounters"]()
    if k.GetProcessIoCounters(row["h"], ctypes.byref(io)):
        best = state.get("best")
        if best is None or io.w_bytes > best["bytes"]:
            state["best"] = {"name": row["name"], "cmd": row["cmd"], "bytes": int(io.w_bytes)}
    if exited:      # its counters are final; the handle held until here is what kept them readable after the exit
        k.CloseHandle(state["live"].pop(pid)["h"])


def sample_writers(handle, state):
    """One look at the job's processes, from the caller's existing poll (no loop of its own). A process that starts AND
    exits between two looks is not seen; one seen once is read exactly, also after it exits. Never raises."""
    if os.name != "nt" or not handle:
        return
    try:
        import ctypes

        k, s = _writer_api()
        live = state.setdefault("live", {})
        ids = s["PidList"]()
        k.QueryInformationJobObject(handle, _JOB_PID_LIST, ctypes.byref(ids), ctypes.sizeof(ids), None)
        for pid in ids.pids[:min(int(ids.listed), _PID_SLOTS)]:
            if pid not in live:
                ph = k.OpenProcess(_QUERY_LIMITED, False, int(pid))
                if ph:
                    name, cmd = _describe(int(pid))
                    live[pid] = {"h": ph, "name": name, "cmd": cmd}
        for pid in list(live):
            _read_writer(k, s, state, pid)
    except Exception:  # noqa: BLE001 -- telemetry must never stop the clock
        pass


def top_writer(state):
    """The process of the run that wrote most: {name, cmd, mb}, or None. Reads once more and closes every handle."""
    if os.name != "nt" or not state:
        return None
    try:
        k, s = _writer_api()
        for pid in list(state.get("live") or {}):
            _read_writer(k, s, state, pid)
        for row in (state.pop("live", None) or {}).values():
            k.CloseHandle(row["h"])
        best = state.get("best")
        return {"name": best["name"], "cmd": best["cmd"], "mb": round(best["bytes"] / _MB, 3)} if best else None
    except Exception:  # noqa: BLE001
        return None


def close_meter(handle):
    """Release the job handle. The job's processes keep running (no kill-on-close)."""
    if os.name != "nt" or not handle:
        return
    try:
        _api()[0].CloseHandle(handle)
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    import json
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=0x08000000 if os.name == "nt" else 0)
    meter = open_meter(child)
    child.wait()
    print(json.dumps({"meter": bool(meter), **read_meter(meter)}))
    close_meter(meter)
