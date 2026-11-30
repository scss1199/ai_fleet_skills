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

The job only COUNTS. No kill-on-close and no restricting limit: the one flag set is JOB_OBJECT_LIMIT_BREAKAWAY_OK,
a permission that keeps CREATE_BREAKAWAY_FROM_JOB working for a rider the way it did outside the job (an
accounting job without it would make such a CreateProcess fail with ACCESS_DENIED). If that flag cannot be set the
job is dropped and the rider runs unmetered. A rider already inside a job (the daemon's own) nests (Windows 8+).
Every function is fail-open: an exception, a non-Windows host or a dead process gives None / {} and HubClock
dispatches and reaps exactly as without this module.
"""
from __future__ import annotations

import os

_JOB_BASIC_AND_IO = 8        # JobObjectBasicAndIoAccountingInformation
_JOB_EXTENDED_LIMIT = 9      # JobObjectExtendedLimitInformation
_LIMIT_BREAKAWAY_OK = 0x00000800
_MB = 1024.0 * 1024.0
_API = {}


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
