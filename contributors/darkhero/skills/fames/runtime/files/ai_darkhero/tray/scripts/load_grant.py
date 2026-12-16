"""Load grant: one owner (ai_darkhero) approves every planned load increase on this box.

Operator 2026-10-24 after two power losses 14 min apart: the trip is a fast load STEP while the box is already
loaded (01:12:54: A770 49 -> 150 W in 1 s on top of ~165 W CPU from four subtitle lanes; 10-05 analysis: the A770 rise
before a crash ranks at the 75.6th percentile, p = 0.0065). The absolute level was lower than loads the box had
carried before. So a job that is about to add load (an A770 batch, one more CPU lane, an Ollama model, a big test run)
asks first, and gets a grant only when:
  1. the last WINDOW_S seconds of CPU + A770 package power were steady: p90 - p10 <= STABLE_SPREAD_W (calibrated
     2026-10-24 on 1,219 quiet seconds: median 21 W, p75 27 W; the 60 s before the 01:12 crash: 31 W),
  2. the step it announces is at most MAX_STEP_W, and now + step stays within BUDGET_W (the 01:12 crash stepped
     from ~230 W to ~313 W; the box carried more before, so this is a margin while the hardware cause is open),
  3. no other grant was given in the last SPACING_S seconds (one increase at a time, each settles before the next),
     and load granted in the last OBSERVE_TO_S seconds that the sensors do not show yet counts against BUDGET_W
     (2026-10-27: a job still loading its model looked steady, so the next +40 W could stack past the budget),
  4. the sensor log is fresh (older than STALE_S = no grant: unknown power is not safe power),
  5. heavy grants repel (operator 2026-11-27, Khan EP11 GUE level repulsion; `_skill/engines/spacing.py`,
     `_lean/fames/Spacing.lean`): a step of HEAVY_W or more waits until the last heavy grant is REPEL_S old, so
     each heavy start's load is in the sensors before the next one is admitted. 24 h before: 470 grants, 25.2 % of
     gaps under a quarter of the mean (Poisson 22.1 %, GUE 1.6 %), 227 of 457 gaps under 120 s.
A job that needs more than MAX_STEP_W ramps itself in steps and asks before each one.

Python:  from load_grant import wait_grant; g = wait_grant("ai_theater/stt", 40, timeout_s=900)  # g["ok"]
CLI:     python load_grant.py wait --owner ai_theater/stt --step 40 [--timeout 900]   (exit 0 granted, 2 not)
         python load_grant.py run --owner seat/tests --step 60 [--max-s 1800] -- python -m pytest -q ...
         python load_grant.py status
State: tray/state/load_grant.json (last grant). Log: tray/logs/load_grant.log (one JSON line per decision).
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TRAY = os.path.dirname(HERE)
if TRAY not in sys.path:
    sys.path.insert(0, TRAY)
import load_posture  # noqa: E402  (tray/load_posture.py: awake | nap | sleep)
import shared_io  # noqa: E402  (tray/shared_io.py: FILE_SHARE_DELETE reads, per-process tmp)
import hwlog_native  # noqa: E402  (tray/hwlog_native.py: Rust hwlog reducers, None when not built)
RING = "D:/__hwlog"
STATE = os.path.join(TRAY, "state", "load_grant.json")
LOCK = os.path.join(TRAY, "state", "load_grant.lock")
RUNNING = os.path.join(TRAY, "state", "load_grant_running")  # one marker per live heavy `run`
QUEUE = os.path.join(TRAY, "state", "load_grant_queue")  # one ticket per live heavy `wait_grant`
TICKET_TTL_S = 30.0       # a waiter re-touches its ticket every poll; silent longer = gone
# Run cap (2026-11-28: an ai_theater/rlz pytest ran 87 min at one full core and held the heavy slot for every waiter).
# Keyed by the owner's last segment; `run --max-s` overrides; at the cap the child tree is ended and the slot freed.
MAX_RUN_S = {"rlz": 3600.0, "tests": 3600.0, "ship": 3600.0}
MAX_RUN_DEFAULT_S = 7200.0
LOG = os.path.join(TRAY, "logs", "load_grant.log")
WINDOW_S = 60
STABLE_SPREAD_W = 30.0
# 250 -> 490 W (operator 2026-12-11 「確實是插座的問題 現在應該是可以解除電流的限制 同時去推動A770做任務」): after the
# outlet move a stepped CPU test reached 244.9 W package with no loss; 490 W = full CPU (PL2 ~253 W) + full A770 (230 W).
# Steadiness window, step limit, spacing, repulsion and the A770 record window are measurement and stay as they were.
BUDGET_W = 490.0
# 40 -> 240 W (operator 2026-12-14 「解除所有因斷電設的限制」: the power losses were the A310 on PEG11, not a load step).
# 240 W covers a full A770 start (~230 W) in one grant; budget, steadiness window, spacing and repulsion stay.
MAX_STEP_W = 240.0
# load posture (operator 2026-11-10, tray/load_posture.py): while the sleep overlay is up a job may step 60 W at a
# time (budget, steadiness window and spacing unchanged); nap and awake keep MAX_STEP_W.
SLEEP_MAX_STEP_W = 240.0
SPACING_S = 20.0
HEAVY_W = 25.0            # 24 h of grants: 288 x 40 W, 42 x 25 W, 61 x 20 W, 78 x 5 W
REPEL_S = 120.0           # = OBSERVE_TO_S: a heavy start has shown its rise by then
STALE_S = 10.0
TAIL_BYTES = 262144
POWER_COLUMNS = ("cpu.CPU Package [W]", "a770.GPU Package [W]")
# A blank cell in a column with a fill counts as that many watts instead of dropping the row (None = required).
# Since the 2026-12-15 reboot (display moved to a GTX 1050 Ti) LibreHardwareMonitor leaves every a770.* cell blank
# while the A770 idles: hwlog-20261216-121427.csv had 4838/18100 rows with A770 values, in ~69 s bursts, while the
# CPU column was always present, so every grant failed too_few_samples. Awake-idle readings in those bursts were
# ~37.4 W; 40 W charges a sleeping card at least its awake idle. A loaded A770 is awake and reports real values.
A770_BLANK_W = 40.0
BLANK_FILL_W = (None, A770_BLANK_W)
# Measured step (operator standing mandate 2026-10-24: darkhero's task allocation). A job is charged what it really
# added, not what it announced: on 2026-10-24 an STT lane asked for +25 W and ran 16 threads, and the box reached 276 W.
# Each grant's rise is measured OBSERVE_FROM_S..OBSERVE_TO_S after it; an owner whose last LEARN_KEEP rises (at least
# two, within LEARN_TTL_S) exceed what it announced by OVERRUN_MARGIN_W is charged their median from then on.
LEARNED = os.path.join(TRAY, "state", "load_grant.learned.json")
OBSERVE_FROM_S, OBSERVE_TO_S = 30.0, 120.0
OVERRUN_MARGIN_W = 15.0
LEARN_KEEP = 3
LEARN_TTL_S = 6 * 3600.0
# Hold (operator 2026-11-17: 「使用它很高機率會當機…除非我們找到一個穩定保證不會當機的策略再真的給A770負載」): an owner whose
# name starts with one of these is refused outright, before any sensor is read, on every host and in every posture.
# Lifting it is the operator's decision: remove the prefix here, re-run load_grant_conformance.py, ship.
HELD_OWNERS: tuple[str, ...] = ()  # lifted by the operator 2026-11-17: 「同時解除 A770 hold，照清單開跑」


def held(owner: str) -> str | None:
    low = (owner or "").strip().lower()
    return next((p for p in HELD_OWNERS if low.startswith(p)), None)


# Job classes (the owner's last segment, as in MAX_RUN_S) that never touch the A770 whatever the seat is called
# (2026-11-28: `sdnext_a770/rlz` cargo test + pytest were refused twice with no_record because the SEAT name holds
# "a770"). Exact last segment only; they still pass every power rule in decide(). A job that loads the card must not
# use one of these names.
CPU_ONLY_CLASSES: tuple[str, ...] = ("rlz",)


def a770_owner(owner: str) -> bool:
    """A job that loads the A770: it needs 15 continuous minutes of sensor record behind it (a770_window)."""
    low = (owner or "").strip().lower()
    if "/" in low and low.rsplit("/", 1)[-1] in CPU_ONLY_CLASSES:
        return False
    return low.startswith(("sdnext",)) or "a770" in low or "ollama" in low


# ---- A770 priority lane (operator 2026-12-14: P1 SD.Next > P3 ollama > P5 CPU-assisted co-compute) ----------------
# One VRAM/compute budget for the card. Extends the power gate above (decide() is untouched: its Lean grid still holds);
# the lane runs inside try_grant under the same file lock, before the watt decision.
#   P1 sdnext_*            exclusive compute. Preempts lower holders (ollama: unload with keep_alive 0; P5: marked
#                          preempted, the caller polls lane_preempted). A second P1 queues: a running generation is
#                          never killed or evicted by anything.
#   P3 ollama (Vulkan)     refused/deferred while P1 holds; evicts P5 when VRAM does not fit.
#   P5 co-compute          refused (fallback "cpu") while P1 or P3 holds, or when it does not fit beside P3.
# Fail-open: a lane bug never blocks the power gate's own answer (the watt rules above stay the hard line).
LANE_STATE = os.path.join(TRAY, "state", "a770_lane.json")
A770_VRAM_MB = 16384
LANE_RESERVE_MB = 1024                      # driver/display headroom, never granted
# Declared footprints, used until a measurement exists. SD.Next: UNKNOWN (no generation was sampled 2026-12-14),
# declared as 12 GB; ollama qwen2.5-coder:14b: hwlog 12-14 21:06-21:15 showed 8.9-9.5 GB; P5 default is small.
LANE_DEFAULT_VRAM_MB = {1: 12288, 3: 9728, 5: 2048}
LANE_LEASE_S = {1: 900.0, 3: 120.0, 5: 1800.0}   # P3 is then kept alive by /api/ps showing a resident model
CLASS_NAMES = {1: "P1", 3: "P3", 5: "P5"}
OLLAMA_URL = "http://127.0.0.1:11434"


def lane_class(owner: str, lane: str | int | None = None) -> int | None:
    """1, 3, 5 or None (not an A770 job). `lane` ('P1'|'P3'|'P5'|1|3|5) is the caller's explicit class and wins."""
    if not a770_owner(owner):
        return None
    if lane is not None:
        n = int(str(lane).upper().lstrip("P"))
        if n in CLASS_NAMES:
            return n
    low = (owner or "").strip().lower()
    if low.startswith("sdnext"):
        return 1
    if "ollama" in low:
        return 3
    return 5


def ollama_ps(timeout: float = 1.5) -> list:
    """[{'name', 'vram_mb'}] of models resident in ollama right now; [] when it is not running or unreadable."""
    import urllib.request

    try:
        with urllib.request.urlopen(OLLAMA_URL + "/api/ps", timeout=timeout) as resp:
            models = json.load(resp).get("models") or []
        return [{"name": m.get("name"), "vram_mb": int((m.get("size_vram") or 0) / 1048576)} for m in models]
    except Exception:  # noqa: BLE001  server down / bad JSON = nothing resident
        return []


def evict_ollama(models: list | None = None, timeout: float = 20.0) -> list:
    """Unload every resident model (keep_alive 0). Returns the names asked to unload. Never touches SD.Next."""
    import urllib.request

    done = []
    for m in (ollama_ps() if models is None else models):
        try:
            req = urllib.request.Request(OLLAMA_URL + "/api/generate", method="POST",
                                         data=json.dumps({"model": m["name"], "keep_alive": 0}).encode(),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=timeout).read()
            done.append(m["name"])
        except Exception:  # noqa: BLE001
            continue
    return done


def _lane_read(path: str | None = None) -> dict:
    try:
        with open(path or LANE_STATE, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _lane_write(d: dict, path: str | None = None) -> None:
    path = path or LANE_STATE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + f".{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh)
    _replace(tmp, path)


def _holder_alive(h: dict) -> bool:
    """A lease whose process died (SD.Next native crash, 2026-12-14) frees the A770 at once, not after lease_s.
    No pid recorded, or psutil missing, = alive (the lease timer still bounds it)."""
    pid = h.get("pid")
    if not pid:
        return True
    try:
        import psutil
        return psutil.pid_exists(int(pid))
    except Exception:
        return True


def lane_holders(state: dict, now: float, resident: list | None = None) -> list:
    """Live holders: unexpired leases, plus ollama models that are resident without a lease (they hold VRAM too,
    whoever loaded them, so P1 can evict them). A P3 lease is live while its model is resident or for the lease."""
    out = [h for h in state.get("holders", []) if now - float(h.get("epoch") or 0) < float(h.get("lease_s") or 0)
           and _holder_alive(h)]
    resident = resident or []
    for h in out:
        if h["cls"] == 3 and resident:
            h["vram_mb"] = max(int(h.get("vram_mb") or 0), sum(m["vram_mb"] for m in resident))
    if resident and not any(h["cls"] == 3 for h in out):
        out.append({"owner": "ollama(resident)", "cls": 3, "vram_mb": sum(m["vram_mb"] for m in resident),
                    "epoch": now, "lease_s": 1.0, "implicit": True})
    return out


def lane_decide(owner: str, cls: int, vram_mb: int, holders: list, budget_mb: int = A770_VRAM_MB - LANE_RESERVE_MB) -> dict:
    """Pure priority decision. {'ok', 'reason', 'evict': [holder owners], 'fallback': 'cpu'|None, 'defer': bool}.
    `defer` = worth queueing (a P1 job is running), else the caller should take its CPU fallback now."""
    others = [h for h in holders if h["owner"] != owner]
    used = sum(int(h.get("vram_mb") or 0) for h in others)
    if vram_mb > budget_mb:
        return {"ok": False, "reason": f"lane: {CLASS_NAMES[cls]} needs {vram_mb} MB > A770 budget {budget_mb} MB",
                "evict": [], "fallback": "cpu" if cls > 1 else None, "defer": False}
    p1 = [h for h in others if h["cls"] == 1]
    if cls == 1:
        if p1:
            return {"ok": False, "reason": f"lane: P1 queued behind {p1[0]['owner']} (a running generation is never preempted)",
                    "evict": [], "fallback": None, "defer": True}
        evict = [h["owner"] for h in sorted(others, key=lambda h: -h["cls"])]      # P5 first, then P3
        # P1 is exclusive compute: every lower holder yields, whether or not it would fit beside it
        return {"ok": True, "reason": "lane: P1 granted" + (f", evicting {evict}" if evict else ""),
                "evict": evict, "fallback": None, "defer": False}
    if p1:
        return {"ok": False, "reason": f"lane: {CLASS_NAMES[cls]} deferred, P1 {p1[0]['owner']} holds the A770",
                "evict": [], "fallback": "cpu", "defer": cls == 3}
    if cls == 3:
        evict = []
        for h in sorted([h for h in others if h["cls"] == 5], key=lambda h: -int(h.get("vram_mb") or 0)):
            if used + vram_mb <= budget_mb:
                break
            evict.append(h["owner"])
            used -= int(h.get("vram_mb") or 0)
        if used + vram_mb > budget_mb:
            return {"ok": False, "reason": f"lane: P3 needs {vram_mb} MB, {used} MB held by other P3",
                    "evict": [], "fallback": "cpu", "defer": True}
        return {"ok": True, "reason": "lane: P3 granted" + (f", preempting {evict}" if evict else ""),
                "evict": evict, "fallback": None, "defer": False}
    higher = [h for h in others if h["cls"] < 5]
    if higher:
        return {"ok": False, "reason": f"lane: P5 falls back to CPU, {higher[0]['owner']} (P{higher[0]['cls']}) holds the A770",
                "evict": [], "fallback": "cpu", "defer": False}
    if used + vram_mb > budget_mb:
        return {"ok": False, "reason": f"lane: P5 needs {vram_mb} MB, {used} MB in use", "evict": [],
                "fallback": "cpu", "defer": False}
    return {"ok": True, "reason": "lane: P5 granted", "evict": [], "fallback": None, "defer": False}


def lane_commit(owner: str, cls: int, vram_mb: int, decision: dict, now: float, state: dict, resident: list,
                path: str | None = None, evictor=None) -> dict:
    """Apply a granted lane decision: evict the yielding holders, record the new lease. Returns the new state."""
    evictor = evictor or evict_ollama
    holders = lane_holders(state, now, resident)
    gone = set(decision.get("evict") or [])
    preempted = dict(state.get("preempted") or {})
    for h in holders:
        if h["owner"] in gone:
            if h["cls"] == 3:
                evictor([m for m in resident])
            else:
                preempted[h["owner"]] = now
    keep = [h for h in holders if h["owner"] not in gone and h["owner"] != owner and not h.get("implicit")]
    keep.append({"owner": owner, "cls": cls, "vram_mb": vram_mb, "epoch": now, "lease_s": LANE_LEASE_S[cls],
                 "pid": os.getpid()})
    new = {"holders": keep, "preempted": {k: v for k, v in preempted.items() if now - v < 3600}}
    _lane_write(new, path)
    return new


def lane_release(owner: str, path: str | None = None) -> bool:
    st = _lane_read(path)
    keep = [h for h in st.get("holders", []) if h.get("owner") != owner]
    changed = len(keep) != len(st.get("holders", []))
    if changed:
        st["holders"] = keep
        _lane_write(st, path)
    return changed


def lane_preempted(owner: str, since: float = 0.0, path: str | None = None) -> bool:
    """Co-compute callers poll this: True once a higher class took the card from `owner` after `since`."""
    return float((_lane_read(path).get("preempted") or {}).get(owner) or 0) > since


def lane_status(now: float | None = None, path: str | None = None) -> dict:
    now = time.time() if now is None else now
    st = _lane_read(path)
    res = ollama_ps()
    return {"holders": lane_holders(st, now, res), "preempted": st.get("preempted") or {}, "ollama_resident": res,
            "budget_mb": A770_VRAM_MB - LANE_RESERVE_MB}


def _log(row: dict) -> None:
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), **row}, ensure_ascii=False) + "\n")
    except OSError:
        pass


REPLACE_TRIES = 6             # ~1.5 s total backoff for a reader/scanner holding the target open


def _replace(tmp: str, dst: str, tries: int = REPLACE_TRIES) -> None:
    """os.replace with a bounded retry on PermissionError (2026-11-23, ai_theater SIMG-329: four parallel film
    processes; WinError 5 on load_grant.learned.json.tmp -> load_grant.learned.json while another process or a
    scanner held the target open without FILE_SHARE_DELETE). Writers already hold LOCK; the retry covers readers."""
    for i in range(tries):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.05 * (2 ** i))


MAX_PLAUSIBLE_W = 1500.0      # CPU + A770 package cannot exceed this; anything above is a corrupt sample


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) != float("inf")


def recent_power(window_s: float = WINDOW_S, ring: str = RING) -> dict:
    """Total CPU + A770 package watts over the last `window_s` seconds of the newest hwlog segment.
    rust/hwlog_reduce when built (byte-identical, tests/test_hwlog_native_parity.py), else the Python below."""
    native = hwlog_native.get()
    if native is not None:
        try:
            return native.recent_power(window_s, ring, time.time(), STALE_S, TAIL_BYTES, list(POWER_COLUMNS),
                                       MAX_PLAUSIBLE_W, list(BLANK_FILL_W))
        except Exception:  # noqa: BLE001 - outside what the port reproduces exactly: the Python original answers
            pass
    return _recent_power_py(window_s, ring)


def _recent_power_py(window_s: float = WINDOW_S, ring: str = RING) -> dict:
    files = sorted(glob.glob(os.path.join(ring, "hwlog-*.csv")), key=os.path.getmtime)
    if not files:
        return {"ok": False, "reason": "no_sensor_log"}
    path = files[-1]
    try:
        age = time.time() - os.path.getmtime(path)
        with open(path, "rb") as fh:
            header = next(csv.reader([fh.readline().decode("utf-8", "replace")]))
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - TAIL_BYTES))
            lines = fh.read().decode("utf-8", "replace").split("\n")[1:-1]
    except (OSError, csv.Error, StopIteration):
        return {"ok": False, "reason": "sensor_log_unreadable"}
    if age > STALE_S:
        return {"ok": False, "reason": f"sensor_log_stale_{age:.0f}s"}
    try:
        idx = [header.index(c) for c in POWER_COLUMNS]
    except ValueError:
        return {"ok": False, "reason": "power_columns_missing"}
    totals = []
    for line in lines[-int(window_s * 2):]:
        row = next(csv.reader([line.rstrip("\r")]), [])
        try:
            tot = 0.0
            for i, fill in zip(idx, BLANK_FILL_W):
                cell = row[i]
                tot += fill if fill is not None and not cell.strip() else float(cell)
        except (ValueError, IndexError):
            continue
        if _finite(tot) and 0 <= tot <= MAX_PLAUSIBLE_W:        # nan / inf / negative / absurd cell = bad sample, skipped
            totals.append(tot)
    totals = totals[-int(window_s):]
    if len(totals) < window_s * 0.8:
        return {"ok": False, "reason": f"too_few_samples_{len(totals)}"}
    ordered = sorted(totals)
    spread = ordered[int(0.9 * (len(ordered) - 1))] - ordered[int(0.1 * (len(ordered) - 1))]
    return {"ok": True, "now_w": round(totals[-1], 1), "min_w": round(ordered[0], 1), "max_w": round(ordered[-1], 1),
            "spread_w": round(spread, 1), "n": len(totals)}


def window_mean(t0: float, t1: float, ring: str = RING) -> float | None:
    """Mean CPU + A770 package watts over rows stamped t0..t1 (epoch) in the newest segment; None with < 20 rows.
    rust/hwlog_reduce when built (byte-identical, tests/test_hwlog_native_parity.py), else the Python below."""
    native, off = hwlog_native.timed()
    if native is not None:
        try:
            return native.window_mean(float(t0), float(t1), ring, off, TAIL_BYTES * 4, list(POWER_COLUMNS), 20)
        except Exception:  # noqa: BLE001 - outside what the port reproduces exactly: the Python original answers
            pass
    return _window_mean_py(t0, t1, ring)


def _window_mean_py(t0: float, t1: float, ring: str = RING) -> float | None:
    files = sorted(glob.glob(os.path.join(ring, "hwlog-*.csv")), key=os.path.getmtime)
    if not files:
        return None
    try:
        with open(files[-1], "rb") as fh:
            header = next(csv.reader([fh.readline().decode("utf-8", "replace")]))
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - TAIL_BYTES * 4))
            lines = fh.read().decode("utf-8", "replace").split("\n")[1:-1]
        idx = [header.index(c) for c in POWER_COLUMNS]
    except (OSError, csv.Error, StopIteration, ValueError):
        return None
    from datetime import datetime
    totals = []
    for line in lines:
        row = next(csv.reader([line.rstrip("\r")]), [])
        try:
            stamp = datetime.fromisoformat(row[0]).timestamp()
            if t0 <= stamp <= t1:
                totals.append(sum(float(row[i]) for i in idx))
        except (ValueError, IndexError):
            continue
    return sum(totals) / len(totals) if len(totals) >= 20 else None


def _learned() -> dict:
    return shared_io.read_json_shared(LEARNED)


def learned_step(owner: str, now: float, learned: dict | None = None) -> float:
    """The watts this owner is charged: the median of its recent measured rises when they overran, else 0."""
    rows = [r for r in (learned if learned is not None else _learned()).get(owner) or []
            if now - float(r.get("at") or 0) < LEARN_TTL_S][-LEARN_KEEP:]
    over = [float(r["rise"]) for r in rows if float(r["rise"]) > float(r["announced"]) + OVERRUN_MARGIN_W]
    if len(rows) < 2 or len(over) < 2:
        return 0.0
    over.sort()
    return over[len(over) // 2]


def observe_last(last: dict, now: float, ring: str = RING) -> dict | None:
    """Measure the previous grant's real rise once its observation window has passed; record it per owner."""
    epoch = float(last.get("epoch") or 0)
    if not epoch or last.get("observed") is not None or now < epoch + OBSERVE_TO_S:
        return None
    before = float((last.get("power") or {}).get("now_w") or 0)
    after = window_mean(epoch + OBSERVE_FROM_S, epoch + OBSERVE_TO_S, ring)
    rise = None if after is None or not before else round(after - before, 1)
    last["observed"] = "unobservable" if rise is None else rise
    if rise is not None:
        doc = _learned()
        rows = (doc.get(last.get("owner") or "?") or []) + [{"at": epoch, "announced": float(last.get("step_w") or 0),
                                                              "rise": rise}]
        doc[last.get("owner") or "?"] = rows[-LEARN_KEEP * 2:]
        try:
            shared_io.write_json_atomic(LEARNED, doc)   # per-process tmp + retry (2026-11-25)
        except PermissionError as exc:
            # learned rows only ever RAISE a later charge; losing one row delays learning, it never loosens the
            # budget, step or spacing checks. A crash here killed the caller's whole job (SIMG-329).
            _log({"ok": None, "owner": last.get("owner"), "reason": f"learned_write_skipped: {exc}"})
    return last


def _last_grant() -> dict:
    return shared_io.read_json_shared(STATE)


def unsettled(last: dict, now: float) -> list:
    """Grants younger than OBSERVE_TO_S, oldest first. A state file written before 2026-10-27 has no 'recent' list;
    its single grant stands in for it."""
    rows = last.get("recent")
    if not isinstance(rows, list):
        rows = [{"owner": last.get("owner"), "charged_w": float(last.get("step_w") or 0), "epoch": last.get("epoch"),
                 "before_w": (last.get("power") or {}).get("now_w")}] if last.get("epoch") else []
    keep = []
    for r in rows:
        try:
            if 0 <= now - float(r["epoch"]) < OBSERVE_TO_S:
                keep.append({"owner": r.get("owner"), "charged_w": float(r.get("charged_w") or 0),
                             "epoch": float(r["epoch"]), "before_w": r.get("before_w")})
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(keep, key=lambda r: r["epoch"])


def pending_w(recent: list, now_w: float) -> float:
    """Watts already granted that the live reading does not show yet (2026-10-27: grants 20 s apart could each see a
    steady box while the earlier job was still loading its model, so two +40 W steps stacked past the budget).
    Everything granted since the oldest unsettled grant, minus the rise the sensors already show since then."""
    if not recent:
        return 0.0
    granted = sum(r["charged_w"] for r in recent)
    try:
        shown = max(0.0, now_w - float(recent[0]["before_w"]))
    except (TypeError, ValueError):
        shown = 0.0                       # baseline unknown: charge the whole grant until it settles
    return round(max(0.0, granted - shown), 1)


def repel(charged_w: float, recent: list, now: float) -> str | None:
    """Refusal reason while a heavy grant younger than REPEL_S stands; None when this step may start.
    Kept out of `decide` (Lean grid, load_grant_conformance.py); proved in _lean/fames/Spacing.lean."""
    if charged_w < HEAVY_W:
        return None
    heavy = [r for r in recent if float(r.get("charged_w") or 0) >= HEAVY_W and 0 <= now - float(r["epoch"]) < REPEL_S]
    if not heavy:
        return None
    r = heavy[-1]
    return f"repel: heavy grant to {r.get('owner')} {now - float(r['epoch']):.0f} s ago (< {REPEL_S:.0f} s)"


def mark_running(owner: str, charged_w: float) -> str:
    """Marker for a live heavy `run` (pid + create time, so a reused pid never counts); cleared by clear_running."""
    import psutil

    os.makedirs(RUNNING, exist_ok=True)
    path = os.path.join(RUNNING, f"{os.getpid()}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"owner": owner, "charged_w": charged_w, "pid": os.getpid(),
                   "created": psutil.Process().create_time()}, fh)
    return path


def clear_running() -> None:
    try:
        os.remove(os.path.join(RUNNING, f"{os.getpid()}.json"))   # this process's own runtime marker only
    except OSError:
        pass


def _ticket_path(pid: int | None = None) -> str:
    return os.path.join(QUEUE, f"{pid or os.getpid()}.json")


def touch_ticket(owner: str, step_w: float, since: float, own: bool = False) -> str:
    """FIFO ticket (2026-11-28: f1s/ship polled 900 s and lost every slot to rlz riders that asked later). Rewritten
    each poll, so its mtime is the heartbeat; `own` = this waiter's last refusal was its own (step/held/A770 window)
    and must not hold the others back."""
    import psutil

    os.makedirs(QUEUE, exist_ok=True)
    path = _ticket_path()
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"owner": owner, "step_w": step_w, "pid": os.getpid(), "created": psutil.Process().create_time(),
                   "since": since, "own": own}, fh)
    return path


def drop_ticket() -> None:
    try:
        os.remove(_ticket_path())   # this process's own ticket only
    except OSError:
        pass


def older_waiter(since: float, me: int | None = None) -> dict | None:
    """Oldest live heavy waiter that asked before `since`. Expired: dead pid (or pid reused: create time differs) or
    no heartbeat for TICKET_TTL_S. Stale files are skipped, never deleted here."""
    if not os.path.isdir(QUEUE):
        return None
    import psutil

    me = os.getpid() if me is None else me
    now = time.time()
    best = None
    for name in os.listdir(QUEUE):
        path = os.path.join(QUEUE, name)
        try:
            if now - os.path.getmtime(path) > TICKET_TTL_S:
                continue
            with open(path, encoding="utf-8") as fh:
                t = json.load(fh)
            pid = int(t["pid"])
            if pid == me or t.get("own") or float(t.get("step_w") or 0) < HEAVY_W or float(t["since"]) >= since:
                continue
            if psutil.Process(pid).create_time() != float(t["created"]):
                continue
        except (OSError, ValueError, KeyError, TypeError, psutil.Error):
            continue
        if best is None or float(t["since"]) < float(best["since"]):
            best = t
    return best


def max_run_s(owner: str, override: float | None = None) -> float:
    if override:
        return float(override)
    return MAX_RUN_S.get(owner.rsplit("/", 1)[-1], MAX_RUN_DEFAULT_S)


HELD_ENV = "LOAD_GRANT_HELD"   # owner|watts|pid|created of the granted `run` whose tree this process lives in


def held_by_parent(step_w: float) -> str | None:
    """Owner of the live granted `run` this process descends from, when that grant already covers `step_w`; else None.
    A test suite running under a grant that itself calls `load_grant.py run` (ai_metadata 2026-11-30: each nested Lean
    scan waited a full repel window, a 90 s suite took 750 s; awake, it waited on its own parent until the timeout) is
    the same job: the parent waits while the child works, so the tree's draw is the step already charged."""
    raw = os.environ.get(HELD_ENV, "")
    if not raw:
        return None
    import psutil

    try:
        owner, watts, pid, created = raw.rsplit("|", 3)
        if not owner or not float(watts) >= float(step_w):       # NaN compares false: refused
            return None
        return owner if psutil.Process(int(pid)).create_time() == float(created) else None
    except (ValueError, TypeError, OSError, psutil.Error):
        return None


def _held_env(owner: str, charged_w: float) -> dict:
    import psutil

    return dict(os.environ, **{HELD_ENV: f"{owner}|{charged_w}|{os.getpid()}|{psutil.Process().create_time()}"})


def _open_meter(proc):
    """(module, job handle) counting the job's whole process tree, or None. Fail-open: no meter, job runs as before."""
    try:
        engines = os.path.join(os.path.dirname(os.path.dirname(TRAY)), "_skill", "engines")
        if engines not in sys.path:
            sys.path.insert(0, engines)
        import hubclock_jobmeter

        handle = hubclock_jobmeter.open_meter(proc)
        return (hubclock_jobmeter, handle) if handle else None
    except Exception:  # noqa: BLE001
        return None


def _log_ran(owner: str, rc, ran_s: float, meter) -> None:
    """One 'ran' row per finished `run` job: what its process tree wrote. ok is None on purpose: ok True/False rows are
    grant decisions (hubclock_board counts them), this row is not one. Never raises."""
    try:
        data = {}
        if meter:
            try:
                data = meter[0].read_meter(meter[1]) or {}
            finally:
                meter[0].close_meter(meter[1])
        _log({"ok": None, "owner": owner, "reason": "ran", "rc": rc, "ran_s": round(ran_s, 1),
              "write_mb": data.get("io_write_mb"), "read_mb": data.get("io_read_mb")})
    except Exception:  # noqa: BLE001
        pass


def end_tree(proc) -> int:
    """Terminate a child and all its descendants (then kill what is left after 5 s); returns how many were ended."""
    import psutil

    try:
        root = psutil.Process(proc.pid)
        tree = root.children(recursive=True) + [root]
    except psutil.Error:
        return 0
    for p in tree:
        try:
            p.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(tree, timeout=5)
    for p in alive:
        try:
            p.kill()
        except psutil.Error:
            pass
    return len(tree)


def busy(posture: str, charged_w: float) -> str | None:
    """operator 2026-11-27 「剛剛又卡頓一次」: the watt gate let ten 40 W RLZ steps stack 120 s apart while the operator
    sat at the box (cargo, rustc, Lean, pytest at once). Awake, a heavy step waits until no other heavy run lives."""
    if posture != "awake" or charged_w < HEAVY_W or not os.path.isdir(RUNNING):
        return None
    import psutil

    for name in os.listdir(RUNNING):
        try:
            with open(os.path.join(RUNNING, name), encoding="utf-8") as fh:
                m = json.load(fh)
            pid = int(m["pid"])
            if psutil.Process(pid).create_time() == float(m["created"]):
                return f"busy: {m.get('owner')} still running (awake: one heavy job at a time)"
        except (OSError, ValueError, KeyError, psutil.Error):
            continue
    return None


def max_step_w(posture: str = "awake") -> float:
    return SLEEP_MAX_STEP_W if posture == "sleep" else MAX_STEP_W


def settling_note(pending: float, granted: bool = False) -> str:
    """Reason-text suffix for load granted earlier that the sensors do not show yet; empty when none.
    Kept out of `decide` so decide holds only the decision the Lean grid checks (load_grant_conformance.py);
    the text itself is checked by tests/test_load_grant.py."""
    if not pending:
        return ""
    return f" (+{pending:.0f} W settling)" if granted else f" + {pending:.0f} W still settling from earlier grants"


def decide(owner: str, step_w: float, power: dict, last: dict, now: float, measured_w: float = 0.0,
           pending: float = 0.0, posture: str = "awake") -> dict:
    """Pure decision (tested without sensors): {'ok': bool, 'reason': str, 'charged_w': float}. `measured_w` is what
    this owner's earlier grants really added (learned_step); it is charged when larger than what it announces.
    `pending` is granted load that has not shown up in the sensors yet (pending_w); it counts against the budget.
    `posture` (load_posture.read()): 'sleep' widens the step to SLEEP_MAX_STEP_W; nap and awake use MAX_STEP_W."""
    # RL gate hunt 2026-11-22: NaN / negative / non-numeric inputs made every comparison below false, so the gate
    # granted (and charged NaN or a negative number) instead of refusing. Unknown or nonsensical input = no grant.
    for _name, _v in (("step", step_w), ("measured", measured_w), ("pending", pending), ("last epoch", last.get("epoch") or 0)):
        if not _finite(_v) or (_v < 0 and _name != "last epoch"):
            return {"ok": False, "reason": f"bad_input_{_name.replace(' ', '_')}"}
    if power.get("ok") and not all(_finite(power.get(k)) and power[k] >= 0 for k in ("now_w", "spread_w")):
        return {"ok": False, "reason": "bad_input_power"}
    limit = max_step_w(posture)
    if measured_w > step_w:
        if measured_w > limit:
            return {"ok": False, "reason": f"step {step_w:.0f} W announced but {owner} measured +{measured_w:.0f} W "
                                           f"> {limit:.0f} W: shrink the job (fewer threads/lanes)"}
        step_w = measured_w
    if step_w > limit:
        return {"ok": False, "reason": f"step {step_w:.0f} W > {limit:.0f} W: ramp in smaller steps"}
    if not power.get("ok"):
        return {"ok": False, "reason": power.get("reason", "power_unknown")}
    level = power["now_w"]
    if power["spread_w"] > STABLE_SPREAD_W:
        # sleep posture (operator 2026-11-11: fill the CPU at night): bursty CPU work never holds a 30 W window, so the
        # gate stayed shut with 100 W of budget unused. There the budget is judged against the window's PEAK instead.
        peak = power.get("max_w")
        if posture != "sleep" or not peak or not _finite(peak) or float(peak) + pending + step_w > BUDGET_W:
            return {"ok": False, "reason": f"unsteady: {power['spread_w']} W spread in {WINDOW_S} s"}
        level = float(power["max_w"])
    if level + pending + step_w > BUDGET_W:
        return {"ok": False, "reason": f"{level} W{settling_note(pending)} + {step_w:.0f} W > budget {BUDGET_W:.0f} W"}
    since = now - float(last.get("epoch") or 0)
    if since < SPACING_S:
        return {"ok": False, "reason": f"last grant {since:.0f} s ago to {last.get('owner')}"}
    return {"ok": True, "charged_w": step_w, "reason": f"steady {power['spread_w']} W spread at {power['now_w']} W"
                                                       + settling_note(pending, granted=True)}


def unmetered_host(ring: str = RING, host: str | None = None) -> bool:
    """A follower (scar3, altos) carries this script through the hub repo but has no sensor ring at all: there is
    nothing to meter, so a grant there passes (2026-11-10: f1s_daily never ticked on scar3, every tick deferred with
    no_sensor_log). darkhero itself keeps deferring when its logger is dead: its ring directory exists."""
    host = (host or socket.gethostname()).lower()
    return not os.path.isdir(ring) and not host.startswith("dark-hero")


def try_grant(owner: str, step_w: float, since: float | None = None, lane: str | int | None = None,
              vram_mb: int | None = None) -> dict:
    """One attempt; the grant is recorded under an exclusive file lock so two jobs never step at the same moment."""
    import msvcrt

    if held(owner):
        return {"ok": False, "held": True, "owner": owner, "step_w": step_w,
                "reason": f"held: {held(owner)}* may not add A770 load until the operator lifts the hold (HELD_OWNERS)"}
    if unmetered_host():
        return {"ok": True, "owner": owner, "step_w": step_w, "charged_w": 0.0, "reason": "unmetered_host"}
    pre = None
    if a770_owner(owner):
        import a770_window

        pre = a770_window.precheck(time.time(), RING)
        if not pre["ok"]:
            return {"ok": False, "owner": owner, "step_w": step_w, "reason": pre["reason"]}
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    with open(LOCK, "a+b") as lock:
        lock.seek(0)  # lock and unlock the same byte: "a+b" opens positioned at the end
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return {"ok": False, "owner": owner, "step_w": step_w, "reason": "another grant is being decided"}
        try:
            now = time.time()
            cls = lane_cls = None
            lane_dec = None
            try:                                   # A770 priority lane; fail-open (the power gate below still decides)
                cls = lane_class(owner, lane)
                if cls:
                    lane_cls = cls
                    lane_state = _lane_read()
                    resident = ollama_ps()
                    vram = int(vram_mb or LANE_DEFAULT_VRAM_MB[cls])
                    lane_dec = lane_decide(owner, cls, vram, lane_holders(lane_state, now, resident))
                    if not lane_dec["ok"]:
                        return {"ok": False, "owner": owner, "step_w": step_w, "reason": lane_dec["reason"],
                                "lane": CLASS_NAMES[cls], "fallback": lane_dec["fallback"], "defer": lane_dec["defer"]}
            except Exception as exc:  # noqa: BLE001
                _log({"ok": None, "owner": owner, "reason": f"lane_error: {exc!r}"})
                lane_dec = None
            last = _last_grant()
            if observe_last(last, now) is not None:     # the previous grant's real rise, measured once
                tmp = STATE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(last, fh)
                _replace(tmp, STATE)
            power = recent_power()
            recent = unsettled(last, now)
            pending = pending_w(recent, power["now_w"]) if power.get("ok") else 0.0
            posture = load_posture.read(now=now)
            result = decide(owner, step_w, power, last, now, learned_step(owner, now), pending, posture)
            result["posture"] = posture
            if result["ok"]:
                why = repel(result["charged_w"], recent, now) or busy(posture, result["charged_w"])
                if not why and result["charged_w"] >= HEAVY_W:
                    w = older_waiter(now if since is None else since)
                    if w:
                        why = f"queued: {w.get('owner')} waiting {now - float(w['since']):.0f} s (FIFO)"
                if why:
                    result = {"ok": False, "reason": why, "posture": posture}
            if result["ok"]:
                recent.append({"owner": owner, "charged_w": result["charged_w"], "epoch": now,
                               "before_w": power.get("now_w")})
                tmp = STATE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump({"owner": owner, "step_w": step_w, "epoch": now, "power": power,
                               "recent": recent}, fh)
                _replace(tmp, STATE)
                if pre is not None:
                    a770_window.open_window(owner, now, pre, "grant")
                if lane_dec is not None:
                    try:
                        lane_commit(owner, lane_cls, vram, lane_dec, now, lane_state, resident)
                        result["lane"] = CLASS_NAMES[lane_cls]
                        result["evicted"] = lane_dec["evict"]
                    except Exception as exc:  # noqa: BLE001
                        _log({"ok": None, "owner": owner, "reason": f"lane_commit_error: {exc!r}"})
            return {**result, "owner": owner, "step_w": step_w, "power": power}
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


SHARED_REASONS = ("unsteady", "repel", "busy", "queued", "another grant", "last grant", "power", "bad_input_power")


def wait_grant(owner: str, step_w: float, timeout_s: float = 900.0, poll_s: float = 2.0,
               lane: str | int | None = None, vram_mb: int | None = None) -> dict:
    start = time.time()
    deadline = start + timeout_s
    heavy = step_w >= HEAVY_W
    own = False
    try:
        while True:
            if heavy:
                try:
                    touch_ticket(owner, step_w, start, own)
                except Exception:  # noqa: BLE001  no ticket = old behaviour, never block the waiter itself
                    pass
            result = try_grant(owner, step_w, since=start, lane=lane, vram_mb=vram_mb)
            # a lower lane class that should not queue (P5, or P3 with no wait left) takes its CPU fallback now
            cpu_now = bool(result.get("fallback")) and not result.get("defer")
            if result["ok"] or cpu_now or time.time() >= deadline or result["reason"].startswith(("step ", "held")):
                _log({k: result[k] for k in ("ok", "owner", "step_w", "reason", "posture", "lane", "fallback", "evicted")
                      if k in result})
                return result
            # over budget is shared; any reason not in the shared list (A770 window etc.) is this waiter's own
            own = not (result["reason"].startswith(SHARED_REASONS) or "budget" in result["reason"])
            time.sleep(poll_s)
    finally:
        if heavy:
            drop_ticket()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("wait", "run"):
        s = sub.add_parser(name)
        s.add_argument("--owner", required=True)
        s.add_argument("--step", type=float, required=True, help="watts this job is about to add")
        s.add_argument("--timeout", type=float, default=900.0)
        if name == "run":
            s.add_argument("--max-s", type=float, default=None,
                           help="end the job tree after this many seconds (default: per owner class, MAX_RUN_S)")
            s.add_argument("command", nargs=argparse.REMAINDER)
        s.add_argument("--lane", default=None, choices=["P1", "P3", "P5"],
                       help="A770 priority class (default: from the owner name: sdnext=P1, ollama=P3, other a770=P5)")
        s.add_argument("--vram", type=int, default=None, help="A770 VRAM MB this job will hold (default per class)")
    sub.add_parser("status")
    sub.add_parser("lane")
    r = sub.add_parser("release")
    r.add_argument("--owner", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "lane":
        print(json.dumps(lane_status(), ensure_ascii=False))
        return 0
    if a.cmd == "release":
        print(json.dumps({"released": lane_release(a.owner), "owner": a.owner}))
        return 0
    if a.cmd == "status":
        print(json.dumps({"power": recent_power(), "last_grant": _last_grant()}, ensure_ascii=False))
        return 0
    nested = held_by_parent(a.step) if a.cmd == "run" else None
    if nested:
        g = {"ok": True, "owner": a.owner, "step_w": a.step, "reason": f"nested under {nested}: its grant covers this step"}
        _log({"ok": None, "owner": a.owner, "reason": "nested", "under": nested, "step_w": a.step})
    else:
        kw = {k: v for k, v in (("lane", a.lane), ("vram_mb", a.vram)) if v is not None}   # unset = the plain call
        g = wait_grant(a.owner, a.step, a.timeout, **kw)
    print(json.dumps({k: g[k] for k in ("ok", "owner", "step_w", "reason", "lane", "fallback") if k in g}, ensure_ascii=False))
    if not g["ok"]:
        return 2
    if a.cmd == "run":
        cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
        # Handles must be passed explicitly: with CREATE_NO_WINDOW and no redirect the child writes to its own hidden
        # console and its whole output is lost (2026-11-25: a pytest run under a grant left nothing but the grant line).
        sys.stdout.flush()
        charged = float(g.get("charged_w") or a.step)
        heavy = not nested and charged >= HEAVY_W       # a nested run never touches its parent's running marker
        if heavy:
            try:
                mark_running(a.owner, float(g.get("charged_w") or a.step))
            except Exception:
                heavy = False                      # no marker = old behaviour; never block the job itself
        try:
            cap = max_run_s(a.owner, a.max_s)
            t_start = time.time()
            # stdin=DEVNULL: with stdout/stderr given, Windows needs all three std handles; a detached caller's
            # invalid stdin made CreateProcess fail with WinError 6/87 (2026-12-15, A770 probe never started).
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr,
                                    env=None if nested else _held_env(a.owner, charged),
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            meter = None if nested else _open_meter(proc)       # the parent's meter already counts this tree
            try:
                rc = proc.wait(timeout=cap)
            except subprocess.TimeoutExpired:
                n = end_tree(proc)
                _log({"ok": False, "owner": a.owner, "killed": n, "reason": f"run cap: ended after {cap:.0f} s"})
                print(f"load_grant: {a.owner} ended at its {cap:.0f} s cap ({n} processes)", file=sys.stderr)
                rc = 124
            if not nested:
                _log_ran(a.owner, rc, time.time() - t_start, meter)
            return rc
        finally:
            if heavy:
                clear_running()
            if not nested and lane_class(a.owner, a.lane):
                try:
                    lane_release(a.owner)          # a `run` job's lane lease ends with its process tree
                except Exception:  # noqa: BLE001
                    pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
