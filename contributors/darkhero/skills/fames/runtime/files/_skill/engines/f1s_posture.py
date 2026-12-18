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
RUNS_KEEP = 300                # run rows [key, start, end, seconds, class, posture, forced, rc] kept for the measurement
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
# 2026-12-11 operator lifted the power-loss limits (losses traced to the wall outlet): SHED_W 240 -> 480 W (load_grant
# budget 490 W minus 10, the old relation), and a busy A770 no longer holds or sheds the CPU fill (utilisation never
# reaches 101 or 102 %; set 20 / 50 to restore the old hold). An unknown A770 reading still means no new load.
SHED_W = 480.0
A770_HOLD = 101.0
A770_SHED = 102.0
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
    for key, empty in (("jobs", {}), ("samples", []), ("yields", []), ("daemon", {}), ("runs", [])):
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


def power_w() -> float | None:
    try:
        import load_grant_client  # noqa: PLC0415
        p = load_grant_client.recent_power()
    except Exception:  # noqa: BLE001 - no sensor reading is an answer: unknown
        return None
    return p.get("now_w") if p.get("ok") else None


# ------------------------------------------------------------------ queue
def add(seat: str, job_id: str, cmd: list[str], step_w: float = DEFAULT_STEP_W, repeat_h: float = 0.0, cwd: str | None = None,
        now: float | None = None, lanes: int = 1, cls: str | None = None, earliest: str | None = None,
        deadline: str | None = None, dur_s: float | None = None) -> dict:
    """Register one job, or `lanes` parallel lanes of it (keys <seat>.<id>.L1..Ln).  Every lane is its own queue
    entry, so sleep runs as many as the CPU target and the grant allow and nap runs NAP_MAX_JOBS; each lane reads
    F1S_LANE / F1S_LANES to take its share of the work (item index % F1S_LANES == F1S_LANE - 1)."""
    lanes = max(1, min(int(lanes), MAX_LANES))
    if lanes > 1:
        out = [_add_one(seat, f"{job_id}.L{i}", cmd, step_w, repeat_h, cwd, now, lane=(i, lanes), cls=cls, earliest=earliest,
                        deadline=deadline, dur_s=dur_s) for i in range(1, lanes + 1)]
        return {"keys": [o["key"] for o in out], "lanes": lanes, "kept": [o["key"] for o in out if o.get("kept")]}
    return _add_one(seat, job_id, cmd, step_w, repeat_h, cwd, now, cls=cls, earliest=earliest, deadline=deadline, dur_s=dur_s)


def _add_one(seat: str, job_id: str, cmd: list[str], step_w: float, repeat_h: float, cwd: str | None, now: float | None,
             lane: tuple | None = None, cls: str | None = None, earliest: str | None = None, deadline: str | None = None,
             dur_s: float | None = None) -> dict:
    if not cmd:
        raise ValueError("a job needs a command after --")
    if not job_id or any(c not in ID_OK for c in job_id) or any(c not in ID_OK for c in seat):
        raise ValueError("seat and id: letters, digits, _ - . only")
    key = f"{seat}.{job_id}"
    job = {"seat": seat, "cmd": list(cmd), "cwd": cwd or os.path.join(HUB, seat), "step_w": min(float(step_w), 60.0),
           "repeat_h": float(repeat_h), "state": "queued", "added": now or _now(), "not_before": 0.0, "runs": 0}
    if lane:
        job.update(lane=int(lane[0]), lanes=int(lane[1]))
    if cls is not None and cls not in ("heavy", "light"):
        raise ValueError("class: heavy or light")
    for name, val in (("earliest", earliest), ("deadline", deadline)):
        if val is not None and _minutes(val) is None:
            raise ValueError(f"{name}: HH:MM")
    for name, val in (("cls", cls), ("earliest", earliest), ("deadline", deadline), ("dur_s", None if dur_s is None else float(dur_s))):
        if val is not None:                       # absent = unchanged (an old entry keeps what it had)
            job[name] = val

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


# ------------------------------------------------------------------ classes, windows, deadlines (2026-12-06 M6)
# operator 2026-12-06: the daily heavy jobs wait for the box to be really free instead of a fixed clock time, and the sleep
# queue spreads over the day.  A queue entry may carry cls "heavy" | "light" (no cls = light = the behaviour before this),
# earliest "HH:MM" (daily earliest start), deadline "HH:MM" (daily latest finish) and dur_s (declared run time; the
# daemon replaces it with the mean of the last 3 measured runs).  A queued job whose latest start (deadline minus run
# time) has come runs anyway, in any posture, still behind the A770 / power guards and load_grant: nothing is skipped
# because the operator stayed home.  Heavy jobs are released only in HEAVY_WINDOWS; at most heavy_k() of them at once.
HEAVY_EVENING = (19, 22)       # sleep posture, every day
HEAVY_WEEKDAY = (8, 18)        # sleep posture, Mon-Fri (operator 2026-12-06: away unless connected remotely; posture still decides)
HEAVY_NIGHT = (23, 7)          # nap hours: sleep or the nap tier
HEAVY_MAX = 3
DEFAULT_DUR_S = 300.0


def _minutes(text) -> int | None:
    try:
        h, m = str(text).strip().split(":")
        h, m = int(h), int(m)
        return h * 60 + m if 0 <= h < 24 and 0 <= m < 60 else None
    except (ValueError, AttributeError):
        return None


def _next_at(base: float, minute: int) -> float:
    """First local wall-clock time of day `minute` (minutes after midnight) at or after epoch `base`."""
    import datetime as dt
    try:
        d = dt.datetime.fromtimestamp(base)
        t = d.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)
        if t < d:
            t += dt.timedelta(days=1)
        return t.timestamp()
    except (OSError, OverflowError, ValueError):      # an epoch the platform cannot show: no window, never a daemon crash
        return base


def est_duration(job: dict) -> float:
    durs = [float(x) for x in job.get("durs") or [] if isinstance(x, (int, float))]
    if durs:
        return sum(durs[-3:]) / len(durs[-3:])
    return float(job.get("dur_s") or DEFAULT_DUR_S)


def eligible_from(job: dict) -> float:
    """When a queued job may next start by its own earliest-start (not_before and, when set, the next `earliest`)."""
    base = float(job.get("not_before") or 0) or float(job.get("ended") or job.get("added") or 0)
    if job.get("unseen_retry"):
        return base                                        # an interrupted run is owed now, not at the next `earliest`
    e = _minutes(job.get("earliest")) if job.get("earliest") else None
    return _next_at(base, e) if e is not None else base


def reap_outcome(job: dict, rc, now: float) -> dict:
    """The ledger change for a job whose process is gone. An exit nobody saw (the daemon that started it was replaced
    and the process tree is gone) is not a completed run: the job is owed one run now, with no run time recorded.
    A second unseen exit in a row is taken as done, so a daemon that keeps restarting cannot loop a job."""
    if rc == UNSEEN and not job.get("unseen_retry"):
        return {"state": "queued", "rc": rc, "last_rc": rc, "ended": now, "pid": None, "forced": False,
                "not_before": now, "unseen_retry": True}
    done = {"state": "done" if rc in (0, UNSEEN) else "failed", "rc": rc, "ended": now, "pid": None, "forced": False,
            "unseen_retry": False}
    if job.get("started"):                                 # the mean of the last 3 run times is the deadline's run time
        dur = round(max(0.0, now - float(job["started"])), 1)
        done["durs"] = ([x for x in job.get("durs") or [] if isinstance(x, (int, float))] + [dur])[-3:]
    if job.get("repeat_h"):
        done.update(state="queued", not_before=now + float(job["repeat_h"]) * 3600, last_rc=rc)
    return done


def force_at(job: dict) -> float | None:
    """The time a queued job runs anyway: its next deadline minus its run time, never before it is eligible."""
    d = _minutes(job.get("deadline")) if job.get("deadline") else None
    if d is None:
        return None
    el = eligible_from(job)
    return max(el, _next_at(el, d) - est_duration(job))


def heavy_window(cur: str, now: float, nap_ready: bool = True) -> bool:
    """True while heavy work may be released: sleep 19-22, sleep Mon-Fri 08-18, sleep or nap tier 23-07."""
    lt = time.localtime(now)
    h = lt.tm_hour
    if cur == "sleep":
        return (HEAVY_EVENING[0] <= h < HEAVY_EVENING[1] or h >= HEAVY_NIGHT[0] or h < HEAVY_NIGHT[1]
                or (lt.tm_wday < 5 and HEAVY_WEEKDAY[0] <= h < HEAVY_WEEKDAY[1]))
    return cur == "nap" and nap_ready and (h >= HEAVY_NIGHT[0] or h < HEAVY_NIGHT[1])


def heavy_k(watts: float | None, step_w: float, cur: str) -> int:
    """How many heavy jobs may run at once: the package-power rule the plan already uses (SHED_W minus now, in steps of the
    job's own step), 1..HEAVY_MAX, and one in the nap tier.  Every start still takes its own load_grant."""
    if watts is None:
        return 1
    room = int((SHED_W - float(watts)) // max(float(step_w), 1.0))
    return max(1, min(HEAVY_MAX, room, 1 if cur == "nap" else HEAVY_MAX))


def plan(cur: str, cpu: float, a770: float | None, watts: float | None, jobs: dict, now: float, on: bool = True,
         since: float = 0.0, step_limit: float = 0.0) -> dict:
    """What one tick does: _plan_core (posture, windows, classes) plus the deadline fallback.  A queued job past its latest
    start (force_at) starts in any posture, a forced job already running is not suspended by awake / nap, and a forced
    one set aside by a guard resumes; the A770 hold / shed, the power shed, an unknown reading, the kill switch and
    load_grant (the daemon asks before every start) still hold it.  Returns also "forced": [keys]."""
    out = _plan_core(cur, cpu, a770, watts, jobs, now, on, since, step_limit)
    out["forced"] = []
    if not on or a770 is None or watts is None or a770 >= A770_HOLD or watts >= SHED_W:
        return out
    # a forced job is not set aside by awake / nap-hold / over-cap (the guards above already returned for A770 and power)
    out["suspend"] = [k for k in out["suspend"] if not jobs[k].get("forced")]
    running = [k for k, j in jobs.items() if j.get("state") == "running"]
    if len(running) >= MAX_JOBS:
        return out
    fits = lambda k: not step_limit or float(jobs[k].get("step_w") or DEFAULT_STEP_W) <= step_limit   # noqa: E731
    back = sorted((k for k, j in jobs.items() if j.get("state") == "suspended" and j.get("forced") and fits(k)),
                  key=lambda k: jobs[k].get("started", 0))
    due = sorted((k for k, j in jobs.items() if j.get("state") == "queued" and float(j.get("not_before") or 0) <= now
                  and fits(k) and (force_at(j) is not None and now >= force_at(j))), key=lambda k: force_at(jobs[k]))
    pick = back[:1] or due[:1]
    if pick and not (cur == "sleep" and cpu >= TARGET_CPU and not back):
        k = pick[0]
        was_set_aside = jobs[k].get("state") == "suspended"
        out["resume"], out["start"] = ([k], []) if was_set_aside else ([], [k])
        out["forced"] = [k]
        out["why"] = f"deadline: {k} runs now ({cur})"
    return out


def _plan_core(cur: str, cpu: float, a770: float | None, watts: float | None, jobs: dict, now: float, on: bool = True,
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
    # classes (M6): a job with no cls / earliest is light and untouched; a heavy one waits for its window and at most
    # heavy_k() run at once; an `earliest` holds any class until its time of day.
    gated = 0
    if any(jobs[k].get("cls") == "heavy" or jobs[k].get("earliest") for k in queued):
        n_heavy = sum(1 for k, j in jobs.items() if j.get("cls") == "heavy" and j.get("state") == "running")
        win = heavy_window(cur, now, nap_ready)
        keep = []
        for k in queued:
            j = jobs[k]
            if j.get("earliest") and now < eligible_from(j):
                gated += 1
            elif j.get("cls") == "heavy" and not (win and n_heavy < heavy_k(watts, float(j.get("step_w") or DEFAULT_STEP_W), cur)):
                gated += 1
            else:
                keep.append(k)
        queued = sorted(keep, key=lambda k: (force_at(jobs[k]) if force_at(jobs[k]) is not None else float("inf"), jobs[k].get("added", 0)))
        queued = sorted(queued, key=lambda k: 0 if (force_at(jobs[k]) is not None and now >= force_at(jobs[k])) else 1)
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
        if gated:
            out["why"] = f"{gated} job(s) wait for their window ({cur})"
        elif waiting:
            out["why"] = f"{waiting} job(s) over the {step_limit:.0f} W step of {cur}: they wait for sleep"
        else:
            out["why"] = "queue empty"
    return out


def why_key(why: str) -> str:
    """A tick's reason with its numbers folded, so the samples tally by cause (\"CPU N% at target\")."""
    return re.sub(r"\d+(\.\d+)?", "N", why or "")[:60]


def runs_summary(doc: dict, now: float | None = None) -> dict:
    """Last 24 h of recorded queue runs: count and CPU-valley spread by class and local hour, how many ran by their
    deadline fallback.  The next measurement compares this and each posture's empty_min with the 2026-12-06 baseline."""
    now = now or _now()
    rows = [r for r in doc.get("runs") or [] if len(r) >= 8 and now - float(r[2]) <= 86400]
    by_hour: dict = {}
    for r in rows:
        h = f"{time.localtime(float(r[1])).tm_hour:02d}"
        by_hour.setdefault(h, {"heavy": 0, "light": 0})[r[4] if r[4] in ("heavy", "light") else "light"] += 1
    return {"n": len(rows), "heavy": sum(1 for r in rows if r[4] == "heavy"), "forced": sum(1 for r in rows if r[6]),
            "failed": sum(1 for r in rows if r[7] not in (0, None)), "by_start_hour": dict(sorted(by_hour.items()))}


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
                 **({"held_by": dict(sorted(b["why"].items(), key=lambda kv: -kv[1])[:4]),
                     "empty_min": round(sum(n for w, n in b["why"].items() if w.startswith("queue empty")) * SAMPLE_S / 60)} if b["why"] else {})}
           for cur, b in by.items()}
    ys = [y["seconds"] for y in doc["yields"] if y["seconds"] is not None]
    states: dict = {}
    for j in doc["jobs"].values():
        states[j.get("state", "?")] = states.get(j.get("state", "?"), 0) + 1
    return {"posture": out, "runs_24h": runs_summary(doc), "yields": len(doc["yields"]), "yield_max_s": max(ys) if ys else None,
            "yield_last_s": doc["yields"][-1]["seconds"] if doc["yields"] else None, "jobs": states}


# ------------------------------------------------------------------ 24 h plan (dry run)
def assumed_posture(t: float, remote: list | None = None) -> str:
    """The posture the 24 h plan assumes (ESTIMATE from the 2026-12-05/06 samples: sleep 08:00-16:30 and 19:00-22:45, nap
    23:00-07:00, awake otherwise; Mon-Fri the away window 08-18 is all sleep).  `remote` = [(from_min, to_min)] awake."""
    lt = time.localtime(t)
    m = lt.tm_hour * 60 + lt.tm_min
    for a, b in remote or []:
        if a <= m < b:
            return "awake"
    if lt.tm_wday < 5 and 480 <= m < 1080:
        return "sleep"
    if 480 <= m < 990 or 1140 <= m < 1365:
        return "sleep"
    return "nap" if (m >= 1380 or m < 420) else "awake"


def simulate(jobs: dict, now: float, hours: float = 24.0, remote: list | None = None, step_s: int = 60,
             cpu: float = 20.0, watts: float = 150.0) -> list:
    """Run plan() on a copy of `jobs` minute by minute under assumed_posture; each start takes est_duration() seconds
    (a suspended job pauses).  Returns [(epoch, key, cls, kind, posture)], kind = fill | resume | deadline.  Pure."""
    jobs = {k: dict(v) for k, v in jobs.items()}
    left = {k: est_duration(j) for k, j in jobs.items()}
    since: dict = {}
    events, last = [], None
    t = now
    while t < now + hours * 3600:
        cur = assumed_posture(t, remote)
        if cur != last:
            since[cur], last = t, cur
        for k, j in jobs.items():                          # progress of the previous minute
            if j.get("state") == "running":
                left[k] -= step_s
                if left[k] <= 0:
                    rep_h = float(j.get("repeat_h") or 0)
                    j.update(state="queued" if rep_h else "done", ended=t, forced=False, not_before=t + rep_h * 3600,
                             durs=([x for x in j.get("durs") or []])[-2:] + [est_duration(j)])
                    left[k] = est_duration(j)
        p = plan(cur, cpu, 0.0, watts, jobs, t, since=since.get(cur, t), step_limit=0.0)
        for k in p["suspend"]:
            jobs[k]["state"] = "suspended"
        for k in p["resume"] + p["start"]:
            kind = "deadline" if k in p["forced"] else ("resume" if k in p["resume"] else "fill")
            jobs[k].update(state="running", started=t, forced=k in p["forced"])
            if k in p["start"]:
                events.append((t, k, jobs[k].get("cls") or "light", kind, cur))
        t += step_s
    return events


def simulate_text(hours: float = 24.0, also: list | None = None, remote: list | None = None, now: float | None = None) -> list:
    now = now or _now()
    doc = load()
    jobs = {k: dict(j) for k, j in doc["jobs"].items() if j.get("state") in ("queued", "suspended", "running")}
    for spec in also or []:
        key, _, rest = spec.partition(":")
        parts = _split_also(rest)
        jobs[key] = {"seat": key.split(".")[0], "cmd": ["(planned)"], "state": "queued", "added": now, "not_before": now,
                     "step_w": parts["step_w"], "repeat_h": parts["repeat_h"],
                     **{n: parts[n] for n in ("cls", "earliest", "deadline", "dur_s") if parts[n]}}
    remote_w = []
    for r in remote or []:
        a, b = r.split("-")
        remote_w.append((_minutes(a), _minutes(b)))
    ev = simulate(jobs, now, hours, remote_w)
    lines = [f"plan from {time.strftime('%a %Y-%m-%d %H:%M', time.localtime(now))} for {hours:g} h; posture ASSUMED (sleep 08:00-16:30 + 19:00-22:45, Mon-Fri sleep 08-18, nap 23-07), "
             f"run time = measured mean of last 3 or declared, queued={sum(1 for j in jobs.values() if j.get('state') == 'queued')}"]
    for t, key, cls, kind, cur in ev:
        j = jobs[key]
        lines.append(f"{time.strftime('%a %H:%M', time.localtime(t))}  {cur:5} {cls:5} {kind:8} {key}  (~{est_duration(j) / 60:.0f} min)")
    lines.append(f"{len(ev)} start(s); never started in this window: " + (", ".join(sorted(k for k, j in jobs.items() if j.get('state') == 'queued' and k not in {e[1] for e in ev})) or "none"))
    return lines


def _split_also(rest: str) -> dict:
    # layout: cls:earliest:deadline:dur_s:repeat_h[:step_w]; HH:MM contains a colon, so re-join by position
    toks = rest.split(":")
    cls = toks[0] if toks and toks[0] in ("heavy", "light") else ""
    toks = toks[1:] if toks else []
    def hm(i):
        return (f"{toks[i]}:{toks[i + 1]}", i + 2) if len(toks) > i + 1 and toks[i] else ("", i + 1)
    earliest, i = hm(0)
    deadline, i = hm(i)
    dur = float(toks[i]) if len(toks) > i and toks[i] else 0.0
    rep_h = float(toks[i + 1]) if len(toks) > i + 1 and toks[i + 1] else 0.0
    step = float(toks[i + 2]) if len(toks) > i + 2 and toks[i + 2] else DEFAULT_STEP_W
    return {"cls": cls, "earliest": earliest, "deadline": deadline, "dur_s": dur, "repeat_h": rep_h, "step_w": step}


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
        import load_grant_client as grant  # noqa: PLC0415
    procs: dict = {}
    psutil.cpu_percent(None)
    last_sample = 0.0
    last_cur = posture()
    usage_box: dict = {}
    last_usage = 0.0
    last_save = 0.0
    pend: dict = {"changes": {}, "yields": [], "samples": [], "used": [], "runs": []}   # not yet in the ledger (flushed every FLUSH_S)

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
            if job.get("started"):                             # M6: every run is recorded
                pend["runs"].append([key, round(float(job["started"])), round(now),
                                     round(max(0.0, now - float(job["started"])), 1), job.get("cls") or "light",
                                     job.get("start_cur"), bool(job.get("forced")), rc if isinstance(rc, int) else None])
            changes[key] = reap_outcome(job, rc, now)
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
                if key in step.get("forced", []):
                    changes[key]["forced"] = True
            else:
                try:
                    started = _start(key, job)
                except OSError as exc:
                    changes.setdefault(key, {}).update(state="failed", rc=None, error=str(exc)[:200], ended=now)
                    continue
                procs[key] = started["proc"]
                changes.setdefault(key, {}).update(state="running", pid=started["pid"], ct=started["ct"], started=now,
                                                   runs=int(job.get("runs") or 0) + 1, start_cur=cur,
                                                   forced=key in step.get("forced", []))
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
            if p["runs"]:
                d["runs"] = ((d.get("runs") or []) + p["runs"])[-RUNS_KEEP:]
            d["daemon"].update(beat=now, why=why, posture=cur)
        update(write)
        touch_beat(now)
        last_save = now
        pend = {"changes": {}, "yields": [], "samples": [], "used": [], "runs": []}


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
    a.add_argument("--class", dest="cls", choices=["heavy", "light"], help="heavy: released only 19-22 / weekday 08-18 / nap hours, at most heavy_k at once")
    a.add_argument("--earliest", help="HH:MM daily earliest start")
    a.add_argument("--deadline", help="HH:MM daily latest finish: not started by deadline minus run time = runs anyway")
    a.add_argument("--dur-s", type=float, help="declared run time (seconds) until the daemon has measured 3 runs")
    a.add_argument("command", nargs=argparse.REMAINDER)
    r = sub.add_parser("remove")
    r.add_argument("key")
    b = sub.add_parser("budget")
    b.add_argument("--base", type=int, default=1)
    b.add_argument("--cap", type=int, default=SLEEP_LANES)
    for name in ("list", "status", "ensure", "orders", "run"):
        sub.add_parser(name)
    pl = sub.add_parser("plan", help="what would start when in the next 24 h, given the queue and an assumed posture schedule (writes nothing)")
    pl.add_argument("--hours", type=float, default=24.0)
    pl.add_argument("--also", action="append", default=[], metavar="seat.id:cls:earliest:deadline:dur_s:repeat_h[:step_w]",
                    help="a queue entry that is not registered yet (empty fields allowed), simulated only")
    pl.add_argument("--remote", action="append", default=[], metavar="HH:MM-HH:MM", help="posture awake in this window (a remote return)")
    u = sub.add_parser("usage", help="CPU hours, machine share and peak RSS per cwd, per posture")
    u.add_argument("--day")
    args = ap.parse_args(argv)
    if args.cmd == "add":
        cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
        print(json.dumps(add(args.seat, args.id, cmd, args.step, args.repeat_h, args.cwd, lanes=args.lanes, cls=args.cls,
                                      earliest=args.earliest, deadline=args.deadline, dur_s=args.dur_s), ensure_ascii=False))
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
    elif args.cmd == "plan":
        for line in simulate_text(hours=args.hours, also=args.also, remote=args.remote):
            print(line)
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
