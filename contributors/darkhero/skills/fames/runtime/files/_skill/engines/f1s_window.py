#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# token-class: ZT
"""f1s_window.py -- each cwd's auto-compact window, set from what its own conversations had to carry. No model call.

operator 2026-11-07: 「讓f1s可以自動依照各cwd特性動態調整」「每個cwd必須維持住的context量不一樣 如果任務變簡單那就該減少 如果變難或流程變得
複雜要馬就是開新的子對話…或是要能自動變大但是又不能大到浪費token一直再重讀一樣的資料」.

Every call re-reads the whole context, so a window wider than the work needs is paid on every call. Per cwd, from its transcripts:
  floor   context of a conversation's first calls: tools, instructions, memory, skills -- paid before any work
  post    context right after a compaction: what the cwd keeps carrying
  grow90  how much one turn adds (90th percentile)
  need    post90 + 1.5 x grow90 + MARGIN: a compaction's survivors plus a heavy turn and a half, under the trigger. Claude Code
          compacts at about window - 30K (measured 2026-11-03: a pin that left 24K of room compacted every 36 calls).
          post90 is the 90th percentile of `post`, not its median: a window sized for the median leaves the upper half of the
          compactions without the room (ai_nuwa 2026-12-01: median 89K gave a 150K window, the day's compactions left
          100-107K, the trigger sat near 117K and Claude Code stopped the conversation with `autocompact_thrashing`).
  stopped Claude Code's own breaker rows (apiError autocompact_thrashing) newer than one run: the conversation is dead until
          the window grows, so the cwd grows a STEP on this run whatever the gap counts say.
The window moves toward `need` by at most STEP a run (easier work -> smaller, harder -> larger) and never above CAP: past CAP a
wider window only re-reads the same data, so the cwd is marked `split` (one child conversation per sub-task) instead of grown.
`fat` marks a cwd whose compactions keep more than FAT above the floor. Each row also carries what f1s_station.py measured for
the cwd (lean headless children, one bounded step each) and an advice: `try` (split/fat, no station data yet), `station`
(runs stay under the cap and pass their verifiers: route bounded steps there), `main` (the station lane failed here).

    python f1s_window.py status            the table, from _registry/f1s-window.json
    python f1s_window.py measure [--days 7] [--apply]
`--apply` writes `autoCompactWindow` into <cwd>/.claude/settings.json (project level; nothing under ~/.claude). New processes only.
f1s_control.tick runs it once a day.
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import f1s_station as station  # noqa: E402
from _paths import REGISTRY  # noqa: E402
from apply_seat_budget import HUB, SKIP, write_text  # noqa: E402

_FW_PROJECTS = Path.home() / ".claude" / "projects"

# GB-5 2026-12-17: token formulas inlined from f1s_waste.py (retired; Rust owner: hub.exe usage), same numbers
_FW_WRITE_5M, _FW_WRITE_1H = 1.25, 2.0


def _fw_size(u: dict) -> int:
    return (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)


def _fw_audit():
    import importlib.util
    spec = importlib.util.spec_from_file_location("f1s_transcript_audit_waste", os.path.join(os.path.dirname(os.path.abspath(__file__)), "f1s-transcript-audit.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


STATE = Path(REGISTRY) / "f1s-window.json"
KEY = "autoCompactWindow"
DEFAULT = 300_000       # the user-level window a cwd without its own value runs on
FLOOR_MIN = 100_000     # the lowest window Claude Code accepts (CLAUDE_CODE_AUTO_COMPACT_WINDOW range 100000-1000000)
CAP = 240_000
STEP = 40_000
MARGIN = 30_000         # the compaction fires this far under the window
HEADROOM = 40_000       # room a turn always gets above what a compaction leaves, whatever the measured growth says
MIN_CALLS = 40          # fewer calls in the window than this says nothing about the cwd
FAT = 50_000
EVERY_S = 20 * 3600
DROP = 0.6              # without a compact_boundary row: a call under this share of the previous one came after a compaction
THRASH_GAP_S = 600      # two compactions closer than this: the window leaves less than one turn of room above what survives
THRASH_MIN = 3          # this many such gaps in the scan, and
THRASH_SHARE = 0.2      # at least this share of the cwd's compactions, grow the window a STEP now, whatever the median says
POST_Q = 0.9            # the share of compactions whose survivors must still get HEADROOM under the trigger
STOP_ERROR = "autocompact_thrashing"   # apiError of the row Claude Code writes when it gives up on a conversation
STOP_FRESH_S = EVERY_S + 6 * 3600      # a stop older than one run already had its STEP


def _q(values: list, p: float) -> float:
    values = sorted(values)
    return values[min(len(values) - 1, int(p * len(values)))] if values else 0


def scan_file(path: str, row: dict) -> None:
    """One main-conversation transcript: floor, context after each compaction, growth per turn."""
    # yang 2026-11-28: ai_theater / sdnext_a770 compacted every ~2 min overnight (120K -> 88-105K, a 0.73-0.88 drop) while
    # DROP alone counted none of those compactions, so `post` read low and the window was set under one turn of room.
    # Claude Code writes a compact_boundary row: the first call after it is `post`, exactly; DROP stays for transcripts without it.
    seen, sizes, turn, last, pending, marked, stamps = set(), [], None, 0, False, False, []
    with open(path, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("isSidechain"):
                continue
            if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
                pending = marked = True
                stamps.append(_sec(d.get("timestamp")))
                if turn:
                    row["grow"].append(last - turn[0])
                    turn = None
                continue
            if d.get("apiError") == STOP_ERROR:
                if _sec(d.get("timestamp")) >= row.get("stop_after", 0):
                    row["stopped"] = row.get("stopped", 0) + 1
                continue
            m = d.get("message") or {}
            if d.get("type") == "user":
                c = m.get("content")
                asked = isinstance(c, str) or (isinstance(c, list) and not any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c))
                if asked and not d.get("isMeta") and turn:
                    row["grow"].append(turn[1] - turn[0])
                    turn = None
                continue
            u, mid = m.get("usage"), m.get("id")
            if not u or not mid or mid in seen:
                continue
            seen.add(mid)
            ctx = _fw_size(u)
            if ctx < 5000:
                continue
            if pending or (not marked and last > 60_000 and ctx < DROP * last):
                pending = False
                row["post"].append(ctx)
                if turn:
                    row["grow"].append(last - turn[0])
                    turn = None
            turn = turn or [ctx, ctx]
            turn[1] = last = ctx
            sizes.append(ctx)
    stamps = [t for t in stamps if t]
    row["thrash"] = row.get("thrash", 0) + sum(1 for a, b in zip(stamps, stamps[1:]) if 0 <= b - a < THRASH_GAP_S)
    if len(sizes) >= 5:
        row["chats"] += 1
        row["floor"].append(min(sizes[:3]))
        row["sizes"] += sizes


def _sec(stamp) -> float:
    """ISO-8601 transcript timestamp -> epoch seconds; 0 when absent or unreadable."""
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def need(row: dict) -> dict | None:
    if len(row["sizes"]) < MIN_CALLS:
        return None
    floor = statistics.median(row["floor"])
    post = statistics.median(row["post"]) if row["post"] else floor + 15_000
    grow90 = _q([g for g in row["grow"] if g > 0], 0.9)
    post_hi = _q(row["post"], POST_Q) if row["post"] else post
    raw = post_hi + max(HEADROOM, 1.5 * grow90) + MARGIN
    return {"chats": row["chats"], "calls": len(row["sizes"]), "floor": int(floor), "post": int(post), "post90": int(post_hi),
            "stopped": int(row.get("stopped", 0)), "grow90": int(grow90),
            "avg": int(statistics.mean(row["sizes"])), "compactions": len(row["post"]), "raw": int(raw),
            "need": int(min(CAP, max(FLOOR_MIN, raw)) // 10_000 * 10_000), "split": raw > CAP, "fat": post - floor > FAT,
            "thrash": int(row.get("thrash", 0))}


def scan(days: float = 7, projects: Path = _FW_PROJECTS, now: float | None = None, seat_of=None) -> dict:
    cutoff = (now or time.time()) - days * 86400
    seat_of = seat_of or _fw_audit().seat_of
    stop_after = (now or time.time()) - STOP_FRESH_S
    rows: dict[str, dict] = collections.defaultdict(lambda: {"chats": 0, "floor": [], "post": [], "grow": [], "sizes": [], "thrash": 0,
                                                             "stopped": 0, "stop_after": stop_after})
    children = station.session_ids(days + 1)      # station children open at 11-28K and would read as a falsely low floor
    for project in glob.glob(str(projects / "*")):
        seat = None
        for path in glob.glob(os.path.join(project, "*.jsonl")):
            try:
                if os.path.getmtime(path) < cutoff or os.path.basename(path)[:-6] in children:
                    continue
                seat = seat or seat_of(os.path.basename(project))
                scan_file(path, rows[seat])
            except OSError:
                continue
    return {seat: stat for seat, stat in ((s, need(r)) for s, r in rows.items()) if stat}


def _settings(hub: str, seat: str) -> str:
    return os.path.join(hub, seat, ".claude", "settings.json")


def current(hub: str, seat: str) -> int:
    try:
        with open(_settings(hub, seat), encoding="utf-8-sig") as fh:
            return int(json.load(fh).get(KEY) or DEFAULT)
    except (OSError, ValueError, TypeError):
        return DEFAULT


STATION_MIN = 3         # station runs before a verdict about the cwd's station lane
STATION_OK = 0.5        # share of verifier-bearing station runs that must pass for the lane to be advised


def advise(stat: dict, st: dict | None) -> str:
    """What the measured station runs say about this cwd: `station` (bounded steps go to lean children), `main` (the station
    lane failed its verifiers here, keep the work in the conversation), `` (nothing measured yet). Split/fat cwds without
    station data are told to `try`."""
    if not st or st["runs"] < STATION_MIN:
        return "try" if stat.get("split") or stat.get("fat") else ""
    if st["with_verifier"] and st["verified"] / st["with_verifier"] < STATION_OK:
        return "main"
    return "station" if st["under_cap"] / st["runs"] >= STATION_OK else "main"


def thrashing(stat: dict) -> bool:
    n = int(stat.get("thrash", 0))
    if int(stat.get("stopped", 0)) > 0:
        return True
    return n >= THRASH_MIN and n >= THRASH_SHARE * max(1, int(stat.get("compactions", 0)))


def plan(stats: dict, hub: str = HUB, stations: dict | None = None) -> dict:
    out = {}
    stations = station.status() if stations is None else stations
    for seat, stat in stats.items():
        if seat in SKIP or not os.path.isdir(os.path.join(hub, seat)):
            continue
        now_at = current(hub, seat)
        target = stat["need"]
        if thrashing(stat):                              # compacting back-to-back: never shrink, grow a STEP now
            target = min(CAP, max(target, now_at + STEP))
        move = max(-STEP, min(STEP, target - now_at))
        st = stations.get(seat)
        out[seat] = {**stat, "window": now_at, "next": now_at + move, "station": st, "advice": advise(stat, st)}
    return out


def apply(rows: dict, hub: str = HUB) -> list[str]:
    """Write each changed window; a settings file that does not parse is left alone. Returns the seats written."""
    wrote = []
    for seat, row in rows.items():
        if row["next"] == row["window"]:
            continue
        path = _settings(hub, seat)
        try:
            with open(path, encoding="utf-8-sig") as fh:
                doc = json.load(fh)
        except FileNotFoundError:
            doc = {}
        except ValueError:
            continue
        doc[KEY] = row["next"]
        write_text(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
        row["window"] = row["next"]
        wrote.append(seat)
    return wrote


def load() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def measure(days: float = 7, do_apply: bool = False, hub: str = HUB, now: float | None = None, projects: Path = _FW_PROJECTS, seat_of=None) -> dict:
    now = now or time.time()
    rows = plan(scan(days, projects, now, seat_of), hub)
    doc = {"at": now, "days": days, "seats": rows, "wrote": apply(rows, hub) if do_apply else []}
    write_text(str(STATE), json.dumps(doc, ensure_ascii=False, indent=1) + "\n")
    return doc


def daily(now: float | None = None) -> dict | None:
    """What f1s_control.tick calls: one measure-and-apply a day."""
    now = now or time.time()
    at = float(load().get("at") or 0)
    return measure(do_apply=True, now=now) if at > now or now - at >= EVERY_S else None


def table(doc: dict) -> list[str]:
    k = lambda v: f"{v / 1000:5.0f}"  # noqa: E731
    lines = ["seat             chats calls floor  post grow90   avg  need window  next  flags      station runs/<=cap/ok  advice"]
    for seat, r in sorted((doc.get("seats") or {}).items(), key=lambda x: -x[1]["calls"]):
        flags = " ".join([f for f in ("split", "fat") if r.get(f)] + (["stopped"] if r.get("stopped") else ["thrash"] if thrashing(r) else []))
        st = r.get("station") or {}
        stn = f"{st['runs']}/{st['under_cap']}/{st['verified']}of{st['with_verifier']}" if st else "-"
        lines.append(f"{seat[:16]:16} {r['chats']:5} {r['calls']:5} {k(r['floor'])} {k(r['post'])}  {k(r['grow90'])} {k(r['avg'])} {k(r['need'])}  {k(r['window'])} {k(r['next'])}  {flags:10} {stn:20} {r.get('advice', '')}")
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    me = sub.add_parser("measure")
    me.add_argument("--days", type=float, default=7)
    me.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    doc = load() if a.cmd == "status" else measure(a.days, a.apply)
    print("\n".join(table(doc)))
    if doc.get("wrote"):
        print("wrote: " + ", ".join(doc["wrote"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
