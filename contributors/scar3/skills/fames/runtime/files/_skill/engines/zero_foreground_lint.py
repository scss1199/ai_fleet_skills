#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# token-class: ZT
"""zero_foreground_lint.py — shared zero-foreground lint for HubClock dispatch gate + static chain scan.

Refuses (does not merely report) when:
  - rider command string contains cmd /c, bare python.exe, powershell -WindowStyle Hidden, etc.
  - execution chain (.vbs → .ps1/.bat, or pythonw → spawned script paths) contains the same.

CITE: zt-foreground-guard.py · zero-foreground-execution.md · workspace-seat-contract.json
"""
from __future__ import annotations

import os
import re
from pathlib import Path

HUB = os.environ.get("AI_WORKSPACE", r"C:\ai_workspace")

# Command-string antipatterns (CHECK 1b + cmd storm)
_CMD_BAD = [
    (re.compile(r"\bcmd\s*/c\b", re.I), "cmd /c launcher (use pythonw/wscript SW_HIDE)"),
    (re.compile(r"\bcmd\.exe\b", re.I), "cmd.exe in rider command"),
    (re.compile(r"powershell(?:\.exe)?\s+.*-WindowStyle\s+Hidden", re.I), "powershell -WindowStyle Hidden (flash risk)"),
    (re.compile(r"powershell(?:\.exe)?\s+.*\s-w\s+hidden\b", re.I), "powershell -w hidden (flash risk)"),
    (re.compile(r"(?<![wW])python\.exe\b"), "python.exe in background rider (use pythonw)"),
    (re.compile(r"\bschtasks\b", re.I), "schtasks in rider command"),
    (re.compile(r"Register-ScheduledTask", re.I), "Register-ScheduledTask in rider command"),
    (re.compile(r"start_tray\.bat", re.I), "start_tray.bat direct (use spawn_tray.py via pythonw)"),
]

# File-content antipatterns for .ps1/.bat/.vbs in execution chain
_FILE_BAD = [
    (re.compile(r"\bcmd\s*/c\b", re.I), "cmd /c in script"),
    (re.compile(r'cmd\.exe\s+/c', re.I), "cmd.exe /c in script"),
    (re.compile(r"powershell(?:\.exe)?\s+.*-WindowStyle\s+Hidden", re.I), "powershell -WindowStyle Hidden in script"),
    (re.compile(r"\$SH\.Run\s*\(\s*[`\"]?cmd\s*/c", re.I), "WScript.Shell.Run cmd /c"),
]

_VBS_RUN = re.compile(r'\.Run\s*\(\s*["\']([^"\']+)["\']', re.I)
_PY_SPAWN = re.compile(
    r'(?:run_hidden|subprocess\.(?:run|Popen)|Popen)\s*\(\s*\[?\s*["\']([^"\']+\.(?:vbs|bat|ps1|py))',
    re.I,
)
_PY_WSCRIPT = re.compile(r'wscript(?:\.exe)?["\',\s]+["\']([^"\']+\.vbs)', re.I)


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def lint_command_string(cmd: str) -> list[dict]:
    hits = []
    if not cmd or not cmd.strip():
        hits.append({"where": "command", "rule": "empty", "detail": "rider command is empty"})
        return hits
    for rx, msg in _CMD_BAD:
        if rx.search(cmd):
            hits.append({"where": "command", "rule": msg, "detail": cmd[:200]})
    # bare .bat/.ps1 without wscript prefix
    low = cmd.lower()
    if re.search(r"\.(bat|ps1)(?:\s|\"|$)", low) and "wscript" not in low and "powershell" not in low:
        if not re.search(r"pythonw.*\.py", low):
            hits.append({
                "where": "command",
                "rule": "bare bat/ps1 in rider (use wscript SW_HIDE or pythonw)",
                "detail": cmd[:200],
            })
    return hits


def _resolve_paths_from_command(cmd: str) -> list[Path]:
    paths: list[Path] = []
    for m in re.finditer(r'([A-Za-z]:\\[^\s"\']+\.(?:py|pyw|vbs|bat|ps1))', cmd, re.I):
        paths.append(Path(m.group(1)))
    return paths


def _chain_from_vbs(vbs: Path) -> list[Path]:
    out = [vbs]
    try:
        raw = vbs.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for m in _VBS_RUN.finditer(raw):
        target = m.group(1).strip()
        if re.search(r"\.ps1$", target, re.I):
            p = Path(target.strip('"'))
            if not p.is_absolute():
                p = vbs.parent / p
            out.append(p)
        elif re.search(r"\.bat$", target, re.I):
            p = Path(target.strip('"'))
            if not p.is_absolute():
                p = vbs.parent / p
            out.append(p)
    return out


def _chain_from_py(py: Path) -> list[Path]:
    out = [py]
    try:
        raw = py.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for rx in (_PY_WSCRIPT, _PY_SPAWN):
        for m in rx.finditer(raw):
            rel = m.group(1)
            p = Path(rel)
            if not p.is_absolute():
                p = py.parent / p
                if not p.exists() and py.parent.parent.exists():
                    p = py.parent.parent / rel
            out.append(p)
    # health_run.vbs → quant_health.ps1 convention
    if py.name.endswith("-tick.py") or py.name.endswith("health-tick.py"):
        vbs = Path(HUB) / "ai_trader" / "health" / "health_run.vbs"
        if vbs.exists():
            out.extend(_chain_from_vbs(vbs))
    return out


def resolve_execution_chain(cmd: str) -> list[Path]:
    seen = set()
    chain: list[Path] = []
    for p in _resolve_paths_from_command(cmd):
        key = _norm(str(p))
        if key in seen:
            continue
        seen.add(key)
        if p.suffix.lower() == ".vbs":
            for c in _chain_from_vbs(p):
                k2 = _norm(str(c))
                if k2 not in seen:
                    seen.add(k2)
                    chain.append(c)
        elif p.suffix.lower() in (".py", ".pyw"):
            for c in _chain_from_py(p):
                k2 = _norm(str(c))
                if k2 not in seen:
                    seen.add(k2)
                    chain.append(c)
        else:
            chain.append(p)
    return chain


def lint_file_content(path: Path) -> list[dict]:
    hits = []
    if not path.exists():
        return hits
    suf = path.suffix.lower()
    if suf not in (".ps1", ".bat", ".vbs", ".py", ".pyw"):
        return hits
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return hits
    for rx, msg in _FILE_BAD:
        for m in rx.finditer(raw):
            lineno = raw.count("\n", 0, m.start()) + 1
            hits.append({
                "where": "%s:%d" % (path, lineno),
                "rule": msg,
                "detail": raw[m.start(): m.start() + 80].strip(),
            })
    return hits


def lint_hubclock_job(job: dict) -> tuple[bool, list[dict]]:
    """Return (ok, violations). ok=False => HubClock must REFUSE dispatch."""
    cmd = (job.get("command") or "").strip()
    jid = job.get("id") or "?"
    viols: list[dict] = []
    for h in lint_command_string(cmd):
        h["job_id"] = jid
        viols.append(h)
    for p in resolve_execution_chain(cmd):
        for h in lint_file_content(p):
            h["job_id"] = jid
            h["chain"] = str(p)
            viols.append(h)
    return (len(viols) == 0, viols)


def lint_all_hubclock_jobs(jobs: list[dict]) -> dict:
    """Pre-flight all riders; returns {ok, blocked: [{id, violations}]}"""
    blocked = []
    for job in jobs:
        ok, viols = lint_hubclock_job(job)
        if not ok:
            blocked.append({"id": job.get("id"), "command": job.get("command"), "violations": viols})
    return {"ok": len(blocked) == 0, "blocked": blocked, "n_jobs": len(jobs)}
