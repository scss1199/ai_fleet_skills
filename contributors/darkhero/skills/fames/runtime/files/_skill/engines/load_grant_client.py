"""Thin client of the box's one load gate: runs `tray.exe load-grant ...` (hidden) and returns its JSON as a dict.
Fails closed: a missing exe, a crash or unparsable output is {"ok": False, "reason": ...}. A caller that proceeds on
a host without the scheduler (another machine) passes missing_ok=True, and only that case returns ok=True."""
from __future__ import annotations

import json
import os
import subprocess

EXE = "C:/ai_workspace/ai_darkhero/rust/target/deploy/tray.exe"
RING = "D:/__hwlog"
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def available() -> bool:
    return os.path.isfile(EXE)


def _call(args: list[str], timeout_s: float, missing_ok: bool = False) -> dict:
    if not available():
        if missing_ok and not os.path.isdir(os.path.dirname(EXE)):  # deploy dir present = exe mid-swap: refuse
            return {"ok": True, "reason": "no load scheduler on this host"}
        return {"ok": False, "reason": "load grant failed: tray.exe missing"}
    try:
        p = subprocess.run([EXE, "load-grant", *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout_s, creationflags=_NOWIN, stdin=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001 - the gate exists but failed: add no load blind
        return {"ok": False, "reason": f"load grant failed: {type(exc).__name__}"}
    for line in reversed((p.stdout or "").splitlines()):
        if line.lstrip().startswith("{"):
            try:
                doc = json.loads(line)
            except ValueError:
                break
            if isinstance(doc, dict):
                return doc
    return {"ok": False, "reason": f"load grant failed: no JSON (rc={p.returncode})"}


def wait_grant(owner: str, step_w: float, timeout_s: float = 900.0, *, lane: str | None = None,
               vram: int | None = None, missing_ok: bool = False) -> dict:
    a = ["wait", "--owner", owner, "--step", repr(float(step_w)), "--timeout", repr(float(timeout_s))]
    if lane:
        a += ["--lane", lane]
    if vram is not None:
        a += ["--vram", str(int(vram))]
    return _call(a, timeout_s + 60.0, missing_ok)


def try_grant(owner: str, step_w: float, *, since: float | None = None, lane: str | None = None,
              vram: int | None = None, missing_ok: bool = False) -> dict:
    a = ["try", "--owner", owner, "--step", repr(float(step_w))]
    if since is not None:
        a += ["--since", repr(float(since))]
    if lane:
        a += ["--lane", lane]
    if vram is not None:
        a += ["--vram", str(int(vram))]
    return _call(a, 60.0, missing_ok)


def recent_power(window_s: float | None = None) -> dict:
    a = ["recent-power"] + (["--window", repr(float(window_s))] if window_s is not None else [])
    return _call(a, 30.0)


_STEPS: dict = {}


def max_step_w(posture: str = "awake") -> float:
    """Largest step the gate allows in a posture; asked once per process. Unknown = 0.0 (the caller applies no filter)."""
    if not _STEPS:
        _STEPS.update(_call(["status"], 30.0).get("max_step_w") or {})
    return float(_STEPS.get(posture, _STEPS.get("awake", 0.0)))


def run_argv(owner: str, step_w: float, cmd: list[str], timeout_s: float | None = None) -> list[str]:
    """argv that runs `cmd` behind the gate (exit 2 = not granted)."""
    a = [EXE, "load-grant", "run", "--owner", owner, "--step", repr(float(step_w))]
    if timeout_s is not None:
        a += ["--timeout", repr(float(timeout_s))]
    return a + ["--", *cmd]
