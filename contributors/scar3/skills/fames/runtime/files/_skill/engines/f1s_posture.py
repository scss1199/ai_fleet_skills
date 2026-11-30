#!/usr/bin/env python3
"""f1s_posture.py -- the box's load posture as a queue every cwd can use: sleep fills the CPU, nap carries a few jobs, awake hands it back.

operator 2026-11-11: when the box goes to sleep mode, let the CPU work through every cwd's deferrable jobs as hard as
the power rails allow; the moment nap mode or normal use is detected, set the low-priority work aside for the
foreground; and make that visible to F1S and every cwd, verified by measurement.

  POSTURE  ai_darkhero/tray/load_posture.py publishes awake | nap | sleep every 5 s (three states since 2026-11-11)
           (tray/state/load_posture.json; older than 30 s reads as awake).  posture() is the hub-side reader.
  QUEUE    any cwd registers CPU-only, resumable work:
               python f1s_posture.py add --seat ai_x --id reindex [--step 40] [--repeat-h 20] [--lanes N] [--cwd DIR] -- python tool.py
           --lanes N registers N parallel lanes of one command (env F1S_LANE 1..N, F1S_LANES N, F1S_POSTURE): the way a
           batch takes more cores in sleep.  A small --repeat-h (0.02) keeps a resumable batch going all night.
  BUDGET   an engine that runs its own long process (a transcription fleet) polls `budget [--base 1] [--cap 4]` or
           lane_budget(): awake = base lanes, nap = NAP_MAX_JOBS after NAP_HOLD_S, sleep = cap.
           one ledger, _registry/f1s-posture.json (jobs, the last SAMPLES_KEEP samples, the last 50 yields).
  DAEMON   `run` (one hidden process, started by ensure()): every TICK_S
             sleep     resume what was set aside, then start queued jobs one per tick while CPU < TARGET_CPU and fewer
                       than MAX_JOBS run; every start / resume first takes a load_grant (250 W budget, 60 W step in
                       sleep, steadiness window) -- no grant, no load.  Jobs run at IDLE priority on all cores,
                       windowless, output to _logs/f1s-posture/<id>.log (overwritten per run).
             nap       the nap load tier (operator 2026-11-11, ai_trader 「照這組送出」): after NAP_HOLD_S of continuous
                       nap (anti-flap) the same fill runs with at most NAP_MAX_JOBS; before that, all suspended.
                       Leaving sleep for nap steps down to this tier.  NAP_HOLD_S is 30 s since 2026-11-11 (measured
                       nap episodes 6 / 135 / 303 s: 180 s left 28% of nap usable); NAP_MAX_JOBS 4 is the operator's
                       instruction, not a measurement: re-read nap CPU, W and yield seconds in `status`.
             awake     every running job is suspended at once (any input = awake); nothing starts.  In nap the
                       daemon reads the input clock itself every tick (input_idle_s), so a key press sets the work
                       aside within TICK_S instead of waiting for the tray's next 5 s publish.
             always    A770 busy (>= A770_HOLD %) holds starts, >= A770_SHED % suspends all; package power above
                       SHED_W suspends the newest job.  Unknown power or A770 state = no new load.
  VERIFY   a sample every SAMPLE_S (posture, CPU %, package W, running jobs) and one row per yield (seconds from the
           posture change to every job suspended).  `status` prints the per-posture means and the yield times; the
           curator sees one line per turn.  Each sample also keeps the tick's reason (digits folded), so a sleep that
           runs ~1 job names what held the rest (held_by: queue empty / not due, grant refused, CPU at target ...)
           instead of being read as a concurrency cap -- MAX_JOBS is already 8.
  SEATS    `orders` sends each live cwd one curator order: register your deferrable CPU work, or answer none.

    python f1s_posture.py status | list | budget | remove <id> | ensure | orders | run
Kill switch: _registry/run-until-done.json  "posture": {"enabled": false}  (the daemon suspends everything and idles).
Nothing here calls a model.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import COMMON as HUB, REGISTRY  # noqa: E402

LEDGER = os.path.join(REGISTRY, "f1s-posture.json")
LOCK = os.path.join(REGISTRY, "f1s-posture.lock")
JOBS_BAK = os.path.join(REGISTRY, "f1s-posture.jobs.bak.json")
BEAT = os.path.join(REGISTRY, "f1s-posture.beat")   # empty file; its mtime is the daemon's heartbeat (metadata write only)
CONFIG = os.path.join(REGISTRY, "run-until-done.json")
TRAY = os.path.join(HUB, "ai_darkhero", "tray")
POSTURE_FILE = os.path.join(TRAY, "state", "load_posture.json")
A770_FILE = os.path.join(TRAY, "state", "fan_load_policy.json")
LOGS = os.path.join(HUB, "_logs", "f1s-posture")
CURATOR_CWD = os.path.join(HUB, "ai_darkhero")
STALE_S = 30.0
TICK_S = 3.0
SAMPLE_S = 30.0
FLUSH_S = 60.0                 # an idle daemon saves the ledger at most this often (2026-11-30: a save per tick wrote 3.3 GB/day)
SAMPLES_KEEP = 2880            # 24 h of 30 s samples
TARGET_CPU = 85.0
MAX_JOBS = 8
# operator 2026-11-11 (nap and sleep must give background work more CPU). Measured the same day: 3 nap episodes of
# 6 / 135 / 303 s; a 180 s hold left 123 of 444 nap seconds usable and every nap sample read "under N s: hold".
# An input still suspends everything within one tick (slowest yield 2.2 s), so the hold only has to cover a flap.
NAP_HOLD_S = 30.0              # nap must hold this long before the nap tier starts / resumes anything
NAP_MAX_JOBS = 4
SLEEP_LANES = 4                # default lane ceiling lane_budget() gives an elastic engine in sleep
MAX_LANES = 8                  # one registration may ask for this many parallel lanes
NAP_IDLE_S = 30.0              # input newer than this while the file still says nap = awake (load_posture.NAP_IDLE_S)
DEFAULT_STEP_W = 40.0
SHED_W = 240.0
A770_HOLD = 20.0
A770_SHED = 50.0
UNSEEN = "exit not observed"
USAGE_S = 60.0                 # how often the daemon charges every process's CPU seconds and RSS to its cwd
USAGE_DAYS = 3
SLOW_PROC_S = 0.008
SEAT_RE = re.compile(r"ai_workspace[\\/]+((?:ai|jci|sdnext|kyloren)_[a-z0-9_]+|_skill|_lean|_harness)", re.I)
ORDER_TITLE = "F1S night queue: register deferrable CPU work"
NO_WINDOW, NEW_GROUP, IDLE_PRIORITY = 0x08000000, 0x00000200, 0x00000040
ID_OK = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-."


def _now() -> float:
    return time.time()


def enabled() -> bool:
    try:
        with open(CONFIG, encoding="utf-8-sig") as fh:
            return (json.load(fh).get("posture") or {}).get("enabled", True) is not False
    except (OSError, ValueError):
        return True


# ------------------------------------------------------------------ ledger
@contextlib.contextmanager
def _locked():
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    fh = open(LOCK, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            for _ in range(200):
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.02)
        yield
    finally:
        if os.name == "nt":
            import msvcrt
            with contextlib.suppress(OSError):
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        fh.close()


def _read(path: str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def load() -> dict:
    """The ledger; a read that fails (a writer's os.replace in flight, a file cut by power loss)
    retries, then falls back to the jobs mirror so the next save never writes an empty queue."""
    doc = None
    for i in range(10):
        try:
            doc = _read(LEDGER)
            break
        except FileNotFoundError:
            doc = {}
            break
        except (OSError, ValueError):
            time.sleep(0.05 * (i + 1))
    if not isinstance(doc, dict):
        doc = {}
    if not doc.get("jobs"):
        try:
            bak = _read(JOBS_BAK)
            if isinstance(bak, dict) and bak.get("jobs") and "jobs" not in doc:
                doc["jobs"] = bak["jobs"]
        except (OSError, ValueError):
            pass
    doc.setdefault("schema", "f1s-posture/1")
    for key, empty in (("jobs", {}), ("samples", []), ("yields", []), ("daemon", {})):
        doc.setdefault(key, empty)
    return doc


def save(doc: dict) -> None:
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, LEDGER)
    jobs = doc.get("jobs") or {}
    try:
        prev = _read(JOBS_BAK).get("jobs")
    except (OSError, ValueError, AttributeError):
        prev = None
    if prev != jobs:
        with contextlib.suppress(OSError):
            with open(JOBS_BAK + ".tmp", "w", encoding="utf-8") as fh:
                json.dump({"jobs": jobs, "at": time.time()}, fh, ensure_ascii=False)
            os.replace(JOBS_BAK + ".tmp", JOBS_BAK)


BEAT_TOUCH_S = STALE_S / 3     # 2026-11-30 SSD wear: every reader judges BEAT against STALE_S, so the idle tick (TICK_S) touches it this often
_last_touch = [0.0]


def touch_beat(now: float | None = None, throttle: bool = False) -> None:
    """Heartbeat without rewriting the ledger: set the mtime of BEAT (created on first use).
    throttle=True (the idle tick) skips the touch while the last one is under BEAT_TOUCH_S old and the file exists."""
    now = now or _now()
    if throttle and 0 <= now - _last_touch[0] < BEAT_TOUCH_S and os.path.exists(BEAT):
        return
    _last_touch[0] = now
    try:
        os.utime(BEAT, (now, now))
    except FileNotFoundError:
        with contextlib.suppress(OSError):
            open(BEAT, "ab").close()
            os.utime(BEAT, (now, now))
    except OSError:
        pass


def last_beat(doc: dict | None = None) -> float:
    """Newest sign of life: the ledger's stored beat or the BEAT file's mtime."""
    stored = float(((doc or {}).get("daemon") or {}).get("beat") or 0)
    try:
        return max(stored, os.path.getmtime(BEAT))
    except OSError:
        return stored


def update(fn):
    """Read-modify-write under the ledger lock: the daemon and a cwd's `add` never lose each other's change."""
    with _locked():
        doc = load()
        out = fn(doc)
        save(doc)
        return out


# ------------------------------------------------------------------ readers
def posture(path: str | None = None, now: float | None = None) -> str:
    """awake | nap | sleep; anything unreadable or older than STALE_S is awake (never a boost by accident)."""
    try:
        with open(path or POSTURE_FILE, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return "awake"
    if (now or _now()) - float(doc.get("at") or 0) > STALE_S:
        return "awake"
    cur = doc.get("posture")
    return cur if cur in ("awake", "nap", "sleep") else "awake"


def posture_since(path: str | None = None, now: float | None = None) -> float:
    """When the current posture began; 0.0 when the file is stale (posture() then reads awake, and the old `since` is
    the previous posture's start, not this one's: 2026-11-11 a 3 s tray gap logged a 26882 s yield)."""
    try:
        with open(path or POSTURE_FILE, encoding="utf-8") as fh:
            doc = json.load(fh)
        if (now or _now()) - float(doc.get("at") or 0) > STALE_S:
            return 0.0
        return float(doc.get("since") or 0.0)
    except (OSError, ValueError, TypeError):
        return 0.0


def input_idle_s() -> float | None:
    """Seconds since the last keyboard / mouse input in this session (GetLastInputInfo); None when it cannot be read,
    which the nap tier treats as somebody typing."""
    if os.name != "nt":
        return None
    try:
        import ctypes

        class _LII(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
        lii = _LII()
        lii.cbSize = ctypes.sizeof(_LII)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        return ((ctypes.windll.kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:  # noqa: BLE001 - no reading is an answer: unknown
        return None


def a770_pct(path: str | None = None, now: float | None = None) -> float | None:
    """A770 utilisation from the tray's load index; None when the reading is missing or stale."""
    try:
        with open(path or A770_FILE, encoding="utf-8") as fh:
            doc = json.load(fh)
        if (now or _now()) - float(doc.get("ts") or 0) > STALE_S:
            return None
        return float(doc["a770"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _grant_module():
    scripts = os.path.join(TRAY, "scripts")
    for p in (TRAY, scripts):
        if p not in sys.path:
            sys.path.insert(0, p)
    import load_grant
    return load_grant


def power_w() -> float | None:
    try:
        p = _grant_module().recent_power()
    except Exception:  # noqa: BLE001 - no sensor reading is an answer: unknown
        return None
    return p.get("now_w") if p.get("ok") else None


# ------------------------------------------------------------------ queue
def add(seat: str, job_id: str, cmd: list[str], step_w: float = DEFAULT_STEP_W, repeat_h: float = 0.0, cwd: str | None = None,
        now: float | None = None, lanes: int = 1) -> dict:
    """Register one job, or `lanes` parallel lanes of it (keys <seat>.<id>.L1..Ln).  Every lane is its own queue
    entry, so sleep runs as many as the CPU target and the grant allow and nap runs NAP_MAX_JOBS; each lane reads
    F1S_LANE / F1S_LANES to take its share of the work (item index % F1S_LANES == F1S_LANE - 1)."""
    lanes = max(1, min(int(lanes), MAX_LANES))
    if lanes > 1:
        out = [_add_one(seat, f"{job_id}.L{i}", cmd, step_w, repeat_h, cwd, now, lane=(i, lanes)) for i in range(1, lanes + 1)]
        return {"keys": [o["key"] for o in out], "lanes": lanes, "kept": [o["key"] for o in out if o.get("kept")]}
    return _add_one(seat, job_id, cmd, step_w, repeat_h, cwd, now)


def _add_one(seat: str, job_id: str, cmd: list[str], step_w: float, repeat_h: float, cwd: str | None, now: float | None,
             lane: tuple | None = None) -> dict:
    if not cmd:
        raise ValueError("a job needs a command after --")
    if not job_id or any(c not in ID_OK for c in job_id) or any(c not in ID_OK for c in seat):
        raise ValueError("seat and id: letters, digits, _ - . only")
    key = f"{seat}.{job_id}"
    job = {"seat": seat, "cmd": list(cmd), "cwd": cwd or os.path.join(HUB, seat), "step_w": min(float(step_w), 60.0),
           "repeat_h": float(repeat_h), "state": "queued", "added": now or _now(), "not_before": 0.0, "runs": 0}
    if lane:
        job.update(lane=int(lane[0]), lanes=int(lane[1]))

    def fn(doc):
        old = doc["jobs"].get(key)
        if old and old.get("state") in ("running", "suspended"):
            return {"key": key, "kept": old["state"]}
        doc["jobs"][key] = {**(old or {}), **job, "runs": (old or {}).get("runs", 0)}
        return {"key": key, "state": "queued"}
    return update(fn)


def remove(key: str) -> bool:
    def fn(doc):
        job = doc["jobs"].get(key)
        if not job or job.get("state") in ("running", "suspended"):
            return False
        del doc["jobs"][key]
        return True
    return update(fn)


def lane_budget(base: int = 1, cap: int = SLEEP_LANES, now: float | None = None, path: str | None = None) -> dict:
    """How many parallel lanes a long-running background engine of any cwd may run right now (the engine keeps its own
    process; this is the posture contract it polls).  awake = base, nap = up to NAP_MAX_JOBS once nap has held
    NAP_HOLD_S, sleep = cap.  Every lane the engine ADDS still asks load_grant first; on a lower answer it lets the
    extra lanes finish their current item and stop.  Unknown / stale posture or the kill switch = base."""
    now = now or _now()
    base = max(0, int(base))
    cap = max(base, int(cap))
    cur, since = posture(path, now), posture_since(path, now)
    if not enabled():
        lanes, why = base, "disabled"
    elif cur == "sleep":
        lanes, why = cap, "sleep: fill"
    elif cur == "nap" and since > 0 and now - since >= NAP_HOLD_S:
        lanes, why = min(cap, max(base, NAP_MAX_JOBS)), "nap tier"
    else:
        lanes, why = base, f"posture {cur}: foreground first"
    return {"posture": cur, "lanes": lanes, "base": base, "cap": cap, "why": why}


# ------------------------------------------------------------------ pure plan
MEASURED_MIN_N = 3             # starts whose rise load_grant measured before a job's announced step may be lowered
MEASURED_HEADROOM = 1.5        # effective step = this x the largest measured rise
MEASURED_FLOOR_W = 10.0


def effective_step(announced: float, rises) -> float:
    """The step a job is charged: what it announced, or less once load_grant has measured it.  Measured 2026-11-11:
    `ai_ziyaoastro.yt-transcripts` announced 60 W, its six measured starts rose at most 22 W, and the 60 W kept it
    out of nap (40 W step) for 81 of 82 nap minutes.  Never above the announcement; fewer than MEASURED_MIN_N
    measurements = the announcement stands."""
    rises = [float(r) for r in rises or []]
    if len(rises) < MEASURED_MIN_N:
        return float(announced)
    return min(float(announced), max(MEASURED_FLOOR_W, MEASURED_HEADROOM * max(rises)))


def measured_rises(path: str | None = None) -> dict:
    """{job key: [rise W, ...]} from load_grant's own measurements of `night/<key>` grants; unreadable = {}."""
    try:
        with open(path or os.path.join(TRAY, "state", "load_grant.learned.json"), encoding="utf-8") as fh:
            doc = json.load(fh)
        return {k[6:]: [r.get("rise") for r in v if isinstance(r.get("rise"), (int, float))]
                for k, v in doc.items() if k.startswith("night/") and isinstance(v, list)}
    except (OSError, ValueError, AttributeError):
        return {}


def plan(cur: str, cpu: float, a770: float | None, watts: float | None, jobs: dict, now: float, on: bool = True,
         since: float = 0.0, step_limit: float = 0.0) -> dict:
    """What one tick does.  Returns {"suspend": [keys], "resume": [keys], "start": [keys], "why": str}; at most one
    resume or start per tick (each is a load step the grant must see settle).  `since` = when the posture began
    (posture_since); nap fills only once it has held NAP_HOLD_S (0.0 = unknown = never)."""
    running = sorted((k for k, j in jobs.items() if j.get("state") == "running"), key=lambda k: jobs[k].get("started", 0))
    suspended = sorted((k for k, j in jobs.items() if j.get("state") == "suspended"), key=lambda k: jobs[k].get("started", 0))
    queued = sorted((k for k, j in jobs.items() if j.get("state") == "queued" and float(j.get("not_before") or 0) <= now),
                    key=lambda k: jobs[k].get("added", 0))
    # `step_limit` = the largest step load_grant allows in this posture (0 = unknown, no filter).  A job that asks
    # for more is not a candidate now: on 2026-11-11 one suspended 60 W job headed the list in nap (40 W step), was
    # refused every tick, and the eight smaller jobs behind it never started (nap 15 min, 0.0 jobs).
    waiting = len(suspended) + len(queued)
    if step_limit:
        fits = lambda k: float(jobs[k].get("step_w") or DEFAULT_STEP_W) <= step_limit   # noqa: E731
        suspended, queued = [k for k in suspended if fits(k)], [k for k in queued if fits(k)]
    out = {"suspend": [], "resume": [], "start": [], "why": ""}
    cap = MAX_JOBS if cur == "sleep" else NAP_MAX_JOBS
    nap_ready = cur == "nap" and since > 0 and now - since >= NAP_HOLD_S
    if not on:
        out.update(suspend=running, why="disabled")
    elif cur == "nap" and not nap_ready:
        out.update(suspend=running, why=f"posture nap under {NAP_HOLD_S:.0f} s: hold")
    elif cur not in ("sleep", "nap"):
        out.update(suspend=running, why=f"posture {cur}: foreground first")
    elif len(running) > cap:
        out.update(suspend=running[cap:], why=f"{cur}: over {cap} jobs")
    elif a770 is not None and a770 >= A770_SHED:
        out.update(suspend=running, why=f"A770 busy {a770:.0f}%")
    elif watts is not None and watts >= SHED_W and running:
        out.update(suspend=running[-1:], why=f"package {watts:.0f} W over {SHED_W:.0f} W")
    elif a770 is None or watts is None:
        out["why"] = "power or A770 reading unknown: no new load"
    elif a770 >= A770_HOLD:
        out["why"] = f"A770 at {a770:.0f}%: hold"
    elif len(running) >= cap:
        out["why"] = f"{cap} jobs running"
    elif cpu >= TARGET_CPU:
        out["why"] = f"CPU {cpu:.0f}% at target"
    elif suspended:
        out.update(resume=suspended[:1], why=f"{cur}: resume")
    elif queued:
        out.update(start=queued[:1], why=f"{cur}: fill")
    else:
        out["why"] = f"{waiting} job(s) over the {step_limit:.0f} W step of {cur}: they wait for sleep" if waiting else "queue empty"
    return out


def why_key(why: str) -> str:
    """A tick's reason with its numbers folded, so the samples tally by cause (\"CPU N% at target\")."""
    return re.sub(r"\d+(\.\d+)?", "N", why or "")[:60]


def verify(doc: dict | None = None) -> dict:
    """The measured answer: per-posture CPU and power, and how fast background work got out of the way."""
    doc = doc or load()
    by: dict = {}
    for t, cur, cpu, watts, running, *why in doc["samples"]:
        b = by.setdefault(cur, {"n": 0, "cpu": 0.0, "w": 0.0, "w_n": 0, "w_max": 0.0, "running": 0.0, "why": {}})
        b["n"] += 1
        if why and why[0]:
            b["why"][why[0]] = b["why"].get(why[0], 0) + 1
        b["cpu"] += cpu
        b["running"] += running
        if watts is not None:
            b["w"] += watts
            b["w_n"] += 1
            b["w_max"] = max(b["w_max"], watts)
    out = {cur: {"minutes": round(b["n"] * SAMPLE_S / 60), "cpu_mean": round(b["cpu"] / b["n"], 1),
                 "w_mean": round(b["w"] / b["w_n"], 1) if b["w_n"] else None, "w_max": round(b["w_max"], 1) if b["w_n"] else None,
                 "jobs_mean": round(b["running"] / b["n"], 2),
                 **({"held_by": dict(sorted(b["why"].items(), key=lambda kv: -kv[1])[:4])} if b["why"] else {})}
           for cur, b in by.items()}
    ys = [y["seconds"] for y in doc["yields"] if y["seconds"] is not None]
    states: dict = {}
    for j in doc["jobs"].values():
        states[j.get("state", "?")] = states.get(j.get("state", "?"), 0) + 1
    return {"posture": out, "yields": len(doc["yields"]), "yield_max_s": max(ys) if ys else None,
            "yield_last_s": doc["yields"][-1]["seconds"] if doc["yields"] else None, "jobs": states}


# ------------------------------------------------------------------ usage by cwd
def seat_of(name: str, cmdline: str, cwd: str, parent_seat: str | None = None) -> str:
    """Whose work a process is (operator 2026-11-12 「監控全部cwd的所有任務…各自cwd背景跑了什麼用多少CPU/RAM」): the seat
    folder named in its command line, else its working directory, else its parent's seat (a model server started by a
    seat's script), else the program's own name in brackets."""
    for text in (cmdline, cwd):
        m = SEAT_RE.search(text or "")
        if m:
            return m.group(1).lower()
    return parent_seat or f"({(name or '?').lower()})"


def usage_fold(usage: dict, day: str, cur: str, seconds: float, groups: dict, keep: int = USAGE_DAYS) -> dict:
    """Add one scan to the ledger: usage[day][posture] = {"seconds": wall seconds scanned, "by": {group: [cpu_s, rss_peak_gb]}}.
    groups = {group: (cpu seconds since the last scan, RSS GB now)}."""
    slot = usage.setdefault(day, {}).setdefault(cur, {"seconds": 0.0, "by": {}})
    slot["seconds"] = round(slot["seconds"] + seconds, 1)
    for g, (cpu_s, rss) in groups.items():
        row = slot["by"].setdefault(g, [0.0, 0.0])
        row[0] = round(row[0] + cpu_s, 2)
        row[1] = round(max(row[1], rss), 3)
    for old in sorted(usage)[:-keep]:
        del usage[old]
    return usage


def usage_table(doc: dict | None = None, day: str | None = None, top: int = 12, ncpu: int | None = None) -> dict:
    """Per posture and cwd: CPU hours, mean share of the whole machine while that posture lasted, peak RSS."""
    usage = (doc or load()).get("usage") or {}
    day = day or (sorted(usage)[-1] if usage else None)
    if ncpu is None:
        ncpu = os.cpu_count() or 1
    out: dict = {}
    for cur, slot in (usage.get(day) or {}).items():
        secs = float(slot.get("seconds") or 0.0)
        rows = sorted(slot["by"].items(), key=lambda kv: -kv[1][0])[:top]
        out[cur] = {"minutes": round(secs / 60),
                    "by": {g: {"cpu_h": round(c / 3600, 2), "machine_pct": round(100 * c / (secs * ncpu), 1) if secs else None,
                               "rss_peak_gb": r} for g, (c, r) in rows if c >= 1.0 or r >= 0.5}}
    return {"day": day, "days": sorted(usage), "posture": out}


def _scan(cache: dict) -> dict:
    """One walk of the process table: CPU seconds each group burned since the previous walk and its RSS now.  The command
    line and cwd of a process are read once; a walk afterwards costs times + memory only.  A process this user cannot
    open (services, System: 157 of 520 on 2026-11-12) makes psutil list the whole system per call, ~50 ms each and 10 s a
    walk, so the first slow answer marks it and it is never asked again: the table is the cwds' work, not the OS's."""
    import psutil
    groups: dict = {}
    seen: dict = {}
    for pid in sorted(psutil.pids()):
        if not pid:
            continue
        old = cache.get(pid)
        if old is not None and old.get("slow"):
            seen[pid] = old
            continue
        try:
            if old is None:
                proc = psutil.Process(pid)
                t0 = time.perf_counter()
                times = proc.cpu_times()
                if time.perf_counter() - t0 > SLOW_PROC_S:
                    seen[pid] = {"slow": True}
                    time.sleep(0.001)                          # psutil holds the GIL: let the queue's tick in between
                    continue
                cmd = cwd = ""
                ppid = None
                with contextlib.suppress(psutil.Error, OSError):
                    cmd = " ".join(proc.cmdline())
                with contextlib.suppress(psutil.Error, OSError):
                    cwd = proc.cwd()
                with contextlib.suppress(psutil.Error, OSError):
                    ppid = proc.ppid()
                parent = (cache.get(ppid) or seen.get(ppid) or {}).get("group") or ""
                group = seat_of(proc.name(), cmd, cwd, None if parent.startswith("(") else parent or None)
                old = {"proc": proc, "group": group, "cpu": None}
            else:
                times = old["proc"].cpu_times()
            cpu = times.user + times.system
            rss = old["proc"].memory_info().rss / 2 ** 30
        except (psutil.Error, OSError):
            continue
        g = groups.setdefault(old["group"], [0.0, 0.0])
        if old["cpu"] is not None and cpu >= old["cpu"]:       # a smaller total = the pid was reused: counted from the next walk
            g[0] += cpu - old["cpu"]
        g[1] += rss
        seen[pid] = {**old, "cpu": cpu}
    cache.clear()
    cache.update(seen)
    return {g: (round(c, 2), round(r, 3)) for g, (c, r) in groups.items()}


def _job_used(job: dict) -> tuple[float, float]:
    """CPU seconds and RSS GB of one running job's process tree, now."""
    import psutil
    cpu_s = rss = 0.0
    for proc in _tree(int(job.get("pid") or 0), job.get("ct")):
        with contextlib.suppress(psutil.Error):
            t = proc.cpu_times()
            cpu_s += t.user + t.system
            rss += proc.memory_info().rss / 2 ** 30
    return round(cpu_s, 1), round(rss, 3)


# ------------------------------------------------------------------ daemon
def _python() -> str:
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "python.exe")
    return cand if os.path.basename(exe).lower() == "pythonw.exe" and os.path.exists(cand) else exe


def _pythonw() -> str:
    cand = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return cand if os.path.exists(cand) else sys.executable


def _tree(pid: int, ct: float | None):
    import psutil
    try:
        proc = psutil.Process(pid)
        if ct is not None and abs(proc.create_time() - ct) > 2.0:
            return []
        return [proc, *proc.children(recursive=True)]
    except psutil.Error:
        return []


def _signal(job: dict, suspend: bool) -> None:
    import psutil
    procs = _tree(int(job.get("pid") or 0), job.get("ct"))
    for proc in (procs if suspend else reversed(procs)):
        with contextlib.suppress(psutil.Error):
            proc.suspend() if suspend else proc.resume()


def _job_env(job: dict | None = None, cur: str | None = None) -> dict:
    """A job's output goes to a log file, where Python falls back to cp950 and one print of U+FFFD kills a 5 h run.
    The job also learns the posture it started in and which lane of how many it is."""
    job = job or {}
    return {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "F1S_POSTURE": cur or posture(),
            "F1S_LANE": str(int(job.get("lane") or 1)), "F1S_LANES": str(int(job.get("lanes") or 1))}


def _start(key: str, job: dict) -> dict:
    import psutil
    os.makedirs(LOGS, exist_ok=True)
    cmd = list(job["cmd"])
    if cmd[0].lower() in ("python", "python.exe", "py"):
        cmd[0] = _python()
    log = open(os.path.join(LOGS, key + ".log"), "wb")
    try:
        proc = subprocess.Popen(cmd, cwd=job.get("cwd") or HUB, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                env=_job_env(job), creationflags=(NO_WINDOW | IDLE_PRIORITY) if os.name == "nt" else 0)
    finally:
        log.close()
    ct = None
    with contextlib.suppress(psutil.Error):
        p = psutil.Process(proc.pid)
        ct = p.create_time()
        p.cpu_affinity(list(range(psutil.cpu_count())))
    return {"proc": proc, "pid": proc.pid, "ct": ct}


def run() -> int:
    import psutil
    me = psutil.Process()
    with contextlib.suppress(psutil.Error):
        me.cpu_affinity(list(range(psutil.cpu_count())))      # a shell-started daemon inherits a one-core mask

    def claim(doc):
        d = doc["daemon"]
        if d.get("pid") and d.get("pid") != os.getpid() and _now() - last_beat(doc) < STALE_S and psutil.pid_exists(int(d["pid"])):
            return False
        doc["daemon"] = {"pid": os.getpid(), "started": _now(), "beat": _now()}
        return True
    if not update(claim):
        return 0
    grant = None
    with contextlib.suppress(Exception):
        grant = _grant_module()
    procs: dict = {}
    psutil.cpu_percent(None)
    last_sample = 0.0
    last_cur = posture()
    usage_box: dict = {}
    last_usage = 0.0
    last_save = 0.0
    pend: dict = {"changes": {}, "yields": [], "samples": [], "used": []}   # not yet in the ledger (flushed every FLUSH_S)

    def usage_loop():                                          # a walk takes seconds: it never sits inside a tick
        cache: dict = {}
        prev = None
        while True:
            time.sleep(USAGE_S)                                # first: the opening walk probes every process (17 s measured)
            with contextlib.suppress(Exception):
                groups = _scan(cache)
                at = _now()
                if prev is not None:
                    usage_box["out"] = (at - prev, groups)
                prev = at
    import threading
    threading.Thread(target=usage_loop, name="f1s-posture-usage", daemon=True).start()
    while True:
        time.sleep(TICK_S)
        now = _now()
        cur, cpu, a770, watts = posture(now=now), psutil.cpu_percent(None), a770_pct(now=now), power_w()
        idle = input_idle_s() if cur == "nap" else None
        typed = cur == "nap" and (idle is None or idle < NAP_IDLE_S)
        if typed:
            cur = "awake"                                      # the posture file is up to POLL_S behind the keyboard
        doc = load()
        if (doc["daemon"] or {}).get("pid") != os.getpid():
            return 0                                           # another daemon took the ledger
        jobs = doc["jobs"]
        changes: dict = {}
        for key, job in jobs.items():                          # reap
            if job.get("state") not in ("running", "suspended"):
                continue
            proc = procs.get(key)
            rc = proc.poll() if proc is not None else (None if _tree(int(job.get("pid") or 0), job.get("ct")) else UNSEEN)
            if rc is None:
                continue
            procs.pop(key, None)
            # a job that outlived the daemon which started it ends unseen: its exit code is unknown, not a failure
            done = {"state": "done" if rc in (0, UNSEEN) else "failed", "rc": rc, "ended": now, "pid": None}
            if job.get("repeat_h"):
                done.update(state="queued", not_before=now + float(job["repeat_h"]) * 3600, last_rc=rc)
            changes[key] = done
        live = {k: {**j, **changes.get(k, {})} for k, j in jobs.items()}
        rises = measured_rises()
        live = {k: {**j, "step_w": effective_step(float(j.get("step_w") or DEFAULT_STEP_W), rises.get(k))} for k, j in live.items()}
        try:
            limit = float(grant.max_step_w(cur)) if grant else 0.0
        except Exception:
            limit = 0.0
        step = plan(cur, cpu, a770, watts, live, now, on=enabled(), since=posture_since(now=now), step_limit=limit)
        for key in step["suspend"]:
            _signal(live[key], True)
            changes.setdefault(key, {}).update(state="suspended")
        for key in step["resume"] + step["start"]:
            job = live[key]
            g = grant.try_grant(f"night/{key}", float(job.get("step_w") or DEFAULT_STEP_W)) if grant else {"ok": False}
            if not g.get("ok"):
                step["why"] = "grant refused: " + str(g.get("reason") or "load_grant unavailable")[:120]
                continue
            if key in step["resume"]:
                _signal(job, False)
                changes.setdefault(key, {}).update(state="running")
            else:
                try:
                    started = _start(key, job)
                except OSError as exc:
                    changes.setdefault(key, {}).update(state="failed", rc=None, error=str(exc)[:200], ended=now)
                    continue
                procs[key] = started["proc"]
                changes.setdefault(key, {}).update(state="running", pid=started["pid"], ct=started["ct"], started=now,
                                                   runs=int(job.get("runs") or 0) + 1)
        yielded = None
        if step["suspend"] and cur != "sleep":
            since = posture_since()
            yielded = {"at": now, "to": cur, "jobs": len(step["suspend"]), "seconds": round(max(0.0, _now() - since), 1) if since else None}
            if typed and idle is not None:                     # the file still says nap: the clock starts at the input
                yielded.update(to="nap-input", seconds=round(idle, 1))
        sample = None
        if now - last_sample >= SAMPLE_S or cur != last_cur:
            n_run = sum(1 for k, j in live.items() if changes.get(k, {}).get("state", j.get("state")) == "running")
            sample = [round(now), cur, round(cpu, 1), watts, n_run, why_key(step["why"])]
            last_sample, last_cur = now, cur

        got = usage_box.pop("out", None)
        used = (time.strftime("%Y-%m-%d", time.localtime(now)), cur, got[0], got[1]) if got else None
        if now - last_usage >= USAGE_S:
            with contextlib.suppress(Exception):               # the count never costs the queue a tick
                for key, job in live.items():                  # and each running job's own tree
                    ch = changes.get(key, {})
                    if ch.get("state", job.get("state")) != "running":
                        continue
                    cpu_s, rss = _job_used({**job, **ch})
                    peak = 0.0 if "started" in ch else float(job.get("rss_peak_gb") or 0.0)   # a new run starts a new peak
                    changes.setdefault(key, {}).update(cpu_s=cpu_s, rss_peak_gb=max(rss, peak))
            last_usage = now

        # A job state change (launch / finish / yield / suspend / resume) is saved this tick; samples, usage counts, the
        # beat and the reason wait for FLUSH_S.  Between saves the beat is the BEAT file's mtime, so the ~230 KB ledger
        # is not rewritten every tick.
        for key, ch in changes.items():
            pend["changes"].setdefault(key, {}).update(ch)
        if yielded and yielded["seconds"] is not None:
            pend["yields"].append(yielded)
        if sample:
            pend["samples"].append(sample)
        if used:
            pend["used"].append(used)
        if not (any("state" in ch for ch in changes.values()) or yielded or now - last_save >= FLUSH_S):
            touch_beat(now, throttle=True)
            continue

        def write(d, p=pend, now=now, why=step["why"], cur=cur):
            for key, ch in p["changes"].items():
                if key in d["jobs"]:
                    d["jobs"][key].update(ch)
            if p["yields"]:
                d["yields"] = (d["yields"] + p["yields"])[-50:]
            if p["samples"]:
                d["samples"] = (d["samples"] + p["samples"])[-SAMPLES_KEEP:]
            for u in p["used"]:
                usage_fold(d.setdefault("usage", {}), *u)
            d["daemon"].update(beat=now, why=why, posture=cur)
        update(write)
        touch_beat(now)
        last_save = now
        pend = {"changes": {}, "yields": [], "samples": [], "used": []}


def daemon_alive(doc: dict | None = None, now: float | None = None) -> bool:
    doc = doc or load()
    return bool(doc["daemon"].get("pid")) and (now or _now()) - last_beat(doc) < STALE_S


def ensure() -> dict:
    """Start the hidden daemon when none is beating.  Called by the tray at start and by f1s_control.tick."""
    if daemon_alive():
        return {"running": True, "started": False}
    proc = subprocess.Popen([_pythonw(), os.path.abspath(__file__), "run"], cwd=HUB, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=(NO_WINDOW | NEW_GROUP) if os.name == "nt" else 0)
    return {"running": True, "started": True, "pid": proc.pid}


# ------------------------------------------------------------------ seats
def order_text(seat: str) -> str:
    return "\n".join([
        "Operator 2026-11-11: while the box is in sleep mode the CPU works through every cwd's deferrable jobs; in nap (a "
        "phone on USB or a remote session, nobody typing) up to four keep going, and any input suspends them all for the foreground. The curator runs the queue; you fill it.",
        "Posture states, limits, the tray and load_grant settings belong to ai_darkhero (operator 2026-11-11): register your jobs, do not propose or measure those settings.",
        "Do, in your own cwd only:",
        "1. List the CPU-bound work you run or schedule that does not need the operator present (reindex, rebuild, backtest, "
        "batch transcription on CPU, test suites, long scans). Leave out anything that uses the A770, needs a login or a "
        "window, calls a paid model, or cannot survive being suspended for hours and resumed.",
        f"2. Register each one: `python C:/ai_workspace/_skill/engines/f1s_posture.py add --seat {seat} --id <short-id> "
        "[--step <watts it adds, default 40, max 60>] [--repeat-h 20] [--lanes N] -- <command>`. A batch that can be split "
        "registers --lanes N (each lane reads F1S_LANE / F1S_LANES and takes item index % F1S_LANES == F1S_LANE - 1) and a "
        "resumable one a small --repeat-h (0.02) so it keeps going all night; an engine with its own long process polls "
        "`f1s_posture.py budget --base 1 --cap 4` and adds lanes in nap and sleep. The command runs windowless at IDLE "
        "priority on all cores from your cwd; its output goes to C:/ai_workspace/_logs/f1s-posture/<seat>.<id>.log. It must "
        "write its results where your own next run reads them, and exit 0 when done.",
        "3. A job that today runs awake at full priority and could wait for the night: move it to the queue and stop the "
        "awake run. Do not add a HubClock rider or a scheduler for this.",
        "4. Answer this order with the ids you registered (`python C:/ai_workspace/_skill/engines/f1s_posture.py list`) "
        "or `none` with the reason. No new .md/.json.",
    ])


def orders() -> dict:
    import curator_orders
    import f1s_fanout
    issued, skipped = {}, {}
    for seat in f1s_fanout.live_seats():
        try:
            if any((o.get("title") or "") == ORDER_TITLE for o in curator_orders.open_orders(seat)):
                skipped[seat] = "open"
                continue
            issued[seat] = curator_orders.issue(seat, ORDER_TITLE, order_text(seat), cwd=CURATOR_CWD)["n"]
        except Exception as exc:  # noqa: BLE001 - one seat failing must not stop the others
            skipped[seat] = type(exc).__name__
    return {"issued": issued, "skipped": skipped}


def curator_line(now: float | None = None) -> str:
    doc = load()
    if not doc["jobs"] and not doc["samples"]:
        return ""
    v = verify(doc)
    sl = v["posture"].get("sleep")
    line = f"F1S NIGHT: posture {posture(now=now)}, daemon {'up' if daemon_alive(doc, now) else 'DOWN (f1s_posture.py ensure)'}, jobs {v['jobs']}"
    if sl:
        line += f"; sleep {sl['minutes']} min at CPU {sl['cpu_mean']}% / {sl['w_mean']} W (max {sl['w_max']} W), {sl['jobs_mean']} jobs"
        if sl.get("held_by"):
            line += f", held by {next(iter(sl['held_by']))}"
    nap = v["posture"].get("nap")
    if nap:
        line += f"; nap {nap['minutes']} min at CPU {nap['cpu_mean']}% / {nap['w_mean']} W, {nap['jobs_mean']} jobs"
    if v["yields"]:
        line += f"; yields {v['yields']}, slowest {v['yield_max_s']} s"
    return line + ". `python _skill/engines/f1s_posture.py status`"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("--seat", required=True)
    a.add_argument("--id", required=True)
    a.add_argument("--step", type=float, default=DEFAULT_STEP_W)
    a.add_argument("--repeat-h", type=float, default=0.0)
    a.add_argument("--cwd")
    a.add_argument("--lanes", type=int, default=1)
    a.add_argument("command", nargs=argparse.REMAINDER)
    r = sub.add_parser("remove")
    r.add_argument("key")
    b = sub.add_parser("budget")
    b.add_argument("--base", type=int, default=1)
    b.add_argument("--cap", type=int, default=SLEEP_LANES)
    for name in ("list", "status", "ensure", "orders", "run"):
        sub.add_parser(name)
    u = sub.add_parser("usage", help="CPU hours, machine share and peak RSS per cwd, per posture")
    u.add_argument("--day")
    args = ap.parse_args(argv)
    if args.cmd == "add":
        cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
        print(json.dumps(add(args.seat, args.id, cmd, args.step, args.repeat_h, args.cwd, lanes=args.lanes), ensure_ascii=False))
    elif args.cmd == "remove":
        print(json.dumps({"removed": remove(args.key)}))
    elif args.cmd == "list":
        for key, j in sorted(load()["jobs"].items()):
            used = f" cpu {j['cpu_s']} s rss {j.get('rss_peak_gb')} GB" if j.get("cpu_s") is not None else ""
            print(f"{key:40} {j.get('state', '?'):10} runs {j.get('runs', 0)} rc {j.get('rc', j.get('last_rc'))}{used} :: {' '.join(j['cmd'])[:90]}")
    elif args.cmd == "status":
        doc = load()
        print(json.dumps({"posture": posture(), "daemon": {**doc["daemon"], "alive": daemon_alive(doc)}, "verify": verify(doc),
                          "yields": doc["yields"][-5:]}, ensure_ascii=False, indent=1))
    elif args.cmd == "usage":
        print(json.dumps(usage_table(day=args.day), ensure_ascii=False, indent=1))
    elif args.cmd == "budget":
        print(json.dumps(lane_budget(args.base, args.cap)))
    elif args.cmd == "ensure":
        print(json.dumps(ensure()))
    elif args.cmd == "orders":
        print(json.dumps(orders(), ensure_ascii=False))
    elif args.cmd == "run":
        return run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
