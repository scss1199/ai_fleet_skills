#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_subproc_win.py — shared windowless subprocess kwargs + silent git env (ZT)."""
from __future__ import annotations

import os
import subprocess
import sys


def hidden_kwargs() -> dict:
    if sys.platform != "win32":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    flags = 0x08000000  # CREATE_NO_WINDOW
    flags |= 0x00004000   # BELOW_NORMAL_PRIORITY_CLASS — don't steal focus
    return {"creationflags": flags, "startupinfo": si}


def silent_git_env() -> dict:
    e = os.environ.copy()
    e["GIT_TERMINAL_PROMPT"] = "0"
    e["GCM_INTERACTIVE"] = "Never"
    e["SSH_ASKPASS"] = ""
    e["DISPLAY"] = ""
    return e


def run_hidden(cmd, **kwargs):
    """subprocess.run with windowless flags (HubClock / hook safe)."""
    kw = hidden_kwargs()
    flags = kw.get("creationflags", 0)
    si = kw.get("startupinfo")
    kwargs.pop("creationflags", None)
    kwargs.pop("startupinfo", None)
    return subprocess.run(cmd, creationflags=flags, startupinfo=si, **kwargs)


def popen_hidden(cmd, **kwargs):
    kw = hidden_kwargs()
    flags = kw.get("creationflags", 0) | 0x00000008  # DETACHED_PROCESS
    si = kw.get("startupinfo")
    kwargs.pop("creationflags", None)
    kwargs.pop("startupinfo", None)
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    kwargs.setdefault("stdout", subprocess.DEVNULL)
    kwargs.setdefault("stderr", subprocess.DEVNULL)
    return subprocess.Popen(cmd, creationflags=flags, startupinfo=si, **kwargs)


def python_exe() -> str:
    """Console python for capture_output text (hooks/preflight). Under a pythonw rider sys.executable is the GUI exe,
    which has no console for CREATE_NO_WINDOW to hide, so every console grandchild (a test's bare git) opened its own
    visible window (f1s-evolve, 2026-11-02). Pass CREATE_NO_WINDOW with it: this exe is a console program."""
    exe = sys.executable
    if exe.lower().endswith("pythonw.exe"):
        c = exe[:-11] + "python.exe"
        if os.path.isfile(c):
            return c
    return exe


def pythonw_exe() -> str:
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        w = exe[:-10] + "pythonw.exe"
        if os.path.isfile(w):
            return w
    return exe
