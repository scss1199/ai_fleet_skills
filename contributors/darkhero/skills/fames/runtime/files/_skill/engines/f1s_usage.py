#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# token-class: ZT
"""F1S weekly token usage per machine, and each machine's share of the four-machine total (operator 2026-12-12).

Unit: weighted tokens as f1s_waste.weight() counts them (input + cache write at 1.25/2.0 + cache read x0.1 + output x5, messages
de-duplicated by message.id, subagent files included) over the last 7 days. One parser: f1s_waste.scan_file; nothing here reads a
transcript line itself.

  darkhero   measured here, written to _registry/f1s-usage/own.json
  scar3/altos  each publishes contributors/<slug>/f1s-daily/usage.json on the ai_fleet_skills carrier (f1s_daily tick calls publish())
  sethchou   its own main chat writes Drive claude_sync/usage/sethchou.json (company laptop: no engines pushed there)

A record older than FRESH_S is shown as offline with its age and a machine with no record as not reporting, never as a number;
the share is taken over fresh machines only. The weekly plan cells follow plan_usage(): the last official reading plus this
machine's tokens since, so they move without a chat asking.

  python f1s_usage.py tick [--force]   collect here, read the others, write fleet.json (the HubClock rider)
  python f1s_usage.py status [--json]  the band line and the table
  python f1s_usage.py line             the one-line band text only
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from _paths import COMMON as HUB, REGISTRY  # noqa: E402
except ImportError:  # pragma: no cover - a bare checkout
    HUB = os.environ.get("AI_WORKSPACE", r"C:\ai_workspace")
    REGISTRY = os.path.join(HUB, "_registry")

OUT = Path(REGISTRY) / "f1s-usage"
OWN, FLEET = OUT / "own.json", OUT / "fleet.json"
PROJECTS = Path.home() / ".claude" / "projects"
MACHINES = ("darkhero", "scar3", "sethchou", "altos")       # machines that report
CELL_ORDER = ("darkhero", "sethchou", "scar3", "altos")     # fixed band order (operator 2026-12-12)
SEP = " || "
DAYS = 7
FRESH_S = 24 * 3600                 # a record older than this is not "this week so far" for the band
REUSE_S = 50 * 60                   # publish() and tick() recompute at most hourly
STALE_S = 10 * 60                   # refresh_if_stale(): the band's fleet.json is recomputed when older than this
CARRIER_FILE = "usage.json"
DRIVE_FILE = "usage/{host}.json"    # below claude_sync
NO_WINDOW = 0x08000000


def _load(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def _save(path: Path, doc) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + "Z"


def _epoch(iso) -> float:
    try:
        return float(calendar.timegm(time.strptime(str(iso)[:19], "%Y-%m-%dT%H:%M:%S")))
    except (ValueError, TypeError):
        return 0.0


def this_host() -> str:
    """darkhero / scar3 / altos / sethchou. f1s_tiers knows the host-name rules (and altos' DESKTOP-xxx node); without it, by prefix."""
    try:
        import subprocess  # noqa: PLC0415 - tiers live in hub.exe (Rust)
        name = subprocess.run([os.path.join(os.environ.get("AI_WORKSPACE", r"C:\ai_workspace"), "_skill", "engines", "rust", "target", "deploy", "hub.exe"), "tiers", "this-machine"], capture_output=True, text=True, timeout=60,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        if name in MACHINES:
            return name
    except Exception:  # noqa: BLE001
        pass
    low = socket.gethostname().strip().lower()
    return next((m for m in MACHINES if low.startswith(m)), "darkhero" if low.startswith("dark-hero") else low)


def collect(days: int = DAYS, now: float | None = None, projects: Path = PROJECTS, host: str = "") -> dict:
    """This machine's weighted tokens over `days`, total and by model family, through f1s_waste.scan_file (one row for every cwd)."""
    # GB-5 2026-12-17: the transcript scan runs in Rust (hub.exe usage collect, byte-identical doc); this scan stays as fallback.
    if Path(projects) == PROJECTS:
        try:
            hx = os.path.join(HUB, "_skill", "engines", "rust", "target", "deploy", "hub.exe")
            r = subprocess.run([hx, "usage", "collect", "--days", str(days), "--now", repr(float(now or time.time())),
                                "--host", host or this_host()], capture_output=True, text=True, timeout=300,
                               stdin=subprocess.DEVNULL, creationflags=NO_WINDOW if os.name == "nt" else 0)
            doc = json.loads(r.stdout)
            if r.returncode == 0 and isinstance(doc.get("tokens"), int):
                return doc
        except Exception:  # noqa: BLE001
            pass
    import glob  # noqa: PLC0415
    import f1s_waste  # noqa: PLC0415
    now = now or time.time()
    cutoff = now - days * 86400
    since = time.strftime("%Y-%m-%dT%H:%M", time.gmtime(cutoff))
    row = f1s_waste.new_row()
    files = 0
    for project in glob.glob(str(Path(projects) / "*")):
        found = [(p, False) for p in glob.glob(os.path.join(project, "*.jsonl"))]
        found += [(p, True) for p in glob.glob(os.path.join(project, "*", "subagents", "*.jsonl"))]
        for path, is_sub in found:
            try:
                if os.path.getmtime(path) < cutoff:
                    continue
                f1s_waste.scan_file(path, row, since, is_sub, "")
                files += 1
            except OSError:
                continue
    return {"schema": 1, "host": host or this_host(), "at": _iso(now), "days": days, "unit": "weighted_tokens_v%d" % f1s_waste.WEIGHTS,
            "tokens": int(round(row["w"])), "calls": row["calls"], "files": files,
            "by_model": {k: int(round(v)) for k, v in sorted((row.get("by_model") or {}).items(), key=lambda kv: -kv[1])}}


def own(now: float | None = None, force: bool = False, days: int = DAYS) -> dict:
    """The record of this machine; recomputed when the stored one is older than REUSE_S."""
    now = now or time.time()
    old = _load(OWN, {})
    if not force and old.get("days") == days and old.get("host") == this_host() and now - _epoch(old.get("at")) < REUSE_S:
        return old
    doc = collect(days, now)
    _save(OWN, doc)
    return doc


# ---- transport ------------------------------------------------------------------------------------------------------

def _carrier():
    import f1s_daily  # noqa: PLC0415
    return f1s_daily._carrier()


def publish(now: float | None = None, force: bool = False) -> dict:
    """Follower side: write contributors/<slug>/f1s-daily/usage.json on the carrier. Fail-open; never raises. Hourly at most."""
    now = now or time.time()
    try:
        stamps = _load(OUT / "stamps.json", {})
        if not force and now - float(stamps.get("published") or 0) < REUSE_S:
            return {"ok": True, "skipped": "fresh"}
        doc = own(now, force=force)
        fjd, repo, slug = _carrier()
        pub = fjd._publish(repo, Path(HUB), {f"contributors/{slug}/f1s-daily/{CARRIER_FILE}": {"usage": doc}},
                           f"chore(f1s-usage/{slug}): weekly tokens")
        if pub.get("ok"):
            stamps["published"] = now
            _save(OUT / "stamps.json", stamps)
        return {"ok": bool(pub.get("ok")), "commit": pub.get("commit"), "error": pub.get("error"), "tokens": doc["tokens"]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}


def carrier_records() -> dict:
    """{slug: usage doc} newest usage.json of every contributor on origin/main of the carrier; {} when unreachable."""
    out: dict = {}
    try:
        fjd, repo, _ = _carrier()
        fjd._fetch(repo, "main")
        ls = fjd.git(repo, "ls-tree", "-r", "--name-only", "origin/main", "contributors")
        for rel in (ls.stdout.splitlines() if ls.returncode == 0 else []):
            parts = rel.split("/")
            if len(parts) != 4 or parts[2] != "f1s-daily" or parts[3] != CARRIER_FILE:
                continue
            show = fjd.git(repo, "show", f"origin/main:{rel}")
            try:
                doc = (json.loads(show.stdout) or {}).get("usage") if show.returncode == 0 else None
            except ValueError:
                doc = None
            if isinstance(doc, dict):
                out[parts[1]] = doc
    except Exception:  # noqa: BLE001
        pass
    return out


def drive_record(host: str = "sethchou") -> dict | None:
    """Drive claude_sync/usage/<host>.json through hub.exe presence drive (rclone); None when it is missing or unreadable."""
    try:
        hub = Path(__file__).with_name("rust") / "target" / "deploy" / "hub.exe"
        r = subprocess.run([str(hub), "presence", "drive", "cat", "@/" + DRIVE_FILE.format(host=host)], capture_output=True, timeout=60,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW if os.name == "nt" else 0)
        ok, body = r.returncode == 0, r.stdout.decode("utf-8", "replace")
        doc = json.loads(body) if ok else None
        return doc if isinstance(doc, dict) else None
    except Exception:  # noqa: BLE001
        return None


# ---- aggregate ------------------------------------------------------------------------------------------------------

def aggregate(records: dict, now: float | None = None, fresh_s: int = FRESH_S) -> dict:
    """records: {machine: doc or None}. Every machine gets a row; a stale or missing one has tokens None and no share."""
    now = now or time.time()
    rows = {}
    for m in MACHINES:
        doc = records.get(m)
        at = _epoch(doc.get("at")) if isinstance(doc, dict) else 0.0
        ok = bool(at) and isinstance(doc.get("tokens"), (int, float)) and doc.get("host", m) == m
        age = now - at if at else None
        fresh = ok and age is not None and -600 <= age <= fresh_s
        rows[m] = {"tokens": int(doc["tokens"]) if fresh else None, "age_s": None if age is None else int(max(age, 0)),
                   "state": "fresh" if fresh else "stale" if ok else "missing", "by_model": doc.get("by_model") if fresh else None}
    total = sum(r["tokens"] for r in rows.values() if r["tokens"] is not None)
    for r in rows.values():
        r["share"] = round(r["tokens"] / total, 4) if r["tokens"] is not None and total else None
    out = {"schema": 1, "at": _iso(now), "days": DAYS, "total": total, "fresh": sum(r["tokens"] is not None for r in rows.values()),
           "hosts": rows}
    out["plan"] = plan_usage(now)                   # weekly windows: official reading + own tokens since (plan_usage)
    out["cells"] = build_cells(out, now)            # the band (f1s-progress-band) draws these; `line` is the same text for other readers
    out["line"] = SEP.join(out["cells"])
    return out


def _human(v: float) -> str:
    return f"{v / 1e9:.1f}B" if v >= 1e9 else f"{v / 1e6:.0f}M" if v >= 1e6 else f"{v / 1e3:.0f}K" if v >= 1e3 else str(int(v))


def _age(s) -> str:
    if s is None:
        return ""
    return f"{s / 86400:.0f}d" if s >= 86400 * 2 else f"{s / 3600:.0f}h"


def order(agg: dict) -> list[str]:
    """Biggest first, the unknown ones last in the fixed machine order (the status table)."""
    rows = agg["hosts"]
    return sorted(MACHINES, key=lambda m: (rows[m]["tokens"] is None, -(rows[m]["tokens"] or 0), MACHINES.index(m)))


WEEK_S = 7 * 86400
OFFICIAL_S = 15 * 60                # an official reading younger than this is shown without the ~ mark
MIN_CAL_TOKENS = 1_000_000          # below this a window is too young to derive percent-per-token from


def _window_tokens(since_ts: float, now: float) -> dict:
    """This machine's weighted tokens from since_ts to now: {'all': n, 'fable': n}. A local transcript scan, zero model tokens."""
    doc = collect(days=max(now - since_ts, 60.0) / 86400, now=now)
    return {"all": float(doc["tokens"]), "fable": float((doc.get("by_model") or {}).get("fable") or 0)}


def plan_usage(now: float | None = None, measure=None) -> dict | None:
    """The plan's weekly windows, kept current between official readings.

    An official reading (get_usage -> f1s_model_lane.py record) is the anchor. Between readings, and after the weekly
    reset, the percentage follows this machine's own tokens at the percent-per-token rate the last reading gave, so the
    band moves with the work instead of waiting for a chat to ask. est=True marks a value that is not the reading itself.
    None only when no reading was ever stored."""
    now = time.time() if now is None else now
    measure = measure or _window_tokens
    try:
        import f1s_model_lane as lane  # noqa: PLC0415
        doc = _load(Path(lane.STATE), {})
        wins, rec_at = doc.get("windows") or {}, float(doc.get("at") or 0)
    except Exception:  # noqa: BLE001
        wins, rec_at = {}, 0.0
    try:
        stamps = _load(OUT / "stamps.json", {})
        cal = stamps.get("plan_cal") or {}
        a = wins.get("all") or {}
        if a and rec_at and rec_at != cal.get("rec_at") and float(a.get("resets") or 0) > rec_at:
            resets = float(a["resets"])
            upto, since = measure(resets - WEEK_S, now), measure(rec_at, now)
            pct, rate = {}, dict(cal.get("rate") or {})
            for k in ("all", "fable"):
                if k in wins:
                    pct[k] = float(wins[k].get("pct") or 0)
                    tok = upto[k] - since[k]
                    if tok >= MIN_CAL_TOKENS and pct[k] > 0:
                        rate[k] = pct[k] / tok
            cal = {"rec_at": rec_at, "resets": resets, "pct": pct, "rate": rate}
            stamps = _load(OUT / "stamps.json", {})
            stamps["plan_cal"] = cal
            _save(OUT / "stamps.json", stamps)
        if not cal:
            return None
        resets, rolled = float(cal["resets"]), False
        while resets <= now:
            resets, rolled = resets + WEEK_S, True
        used = measure(resets - WEEK_S if rolled else float(cal["rec_at"]), now)
        out = {"resets": resets, "est": rolled or now - float(cal["rec_at"]) > OFFICIAL_S, "official_at": float(cal["rec_at"])}
        for k in ("all", "fable"):
            base, rate = (cal.get("pct") or {}).get(k), (cal.get("rate") or {}).get(k)
            if base is None or (rolled and rate is None):
                continue
            out["pct" if k == "all" else k] = round(min(100.0, (0.0 if rolled else float(base)) + used[k] * float(rate or 0)), 1)
        return out if "pct" in out else None
    except Exception:  # noqa: BLE001 - fail open: the cell says the reading is missing
        return None


def countdown(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 86400}d{s % 86400 // 3600}h"


def build_cells(agg: dict, now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    plan = agg.get("plan")
    if plan and float(plan.get("resets") or 0) > now:
        mark = "~" if plan.get("est") else ""
        cells = [f"週用量 {mark}{plan['pct']:.0f}% ({countdown(plan['resets'] - now)})"]
        if plan.get("fable") is not None:
            cells.append(f"Fable {mark}{plan['fable']:.0f}%")
    else:
        cells = ["週用量 未讀取"]
    for m in CELL_ORDER:
        r = agg["hosts"][m]
        if r["tokens"] is not None:
            cells.append(f"{m} {r['share']:.0%} ({_human(r['tokens'])})")
        elif r["state"] == "stale":
            cells.append(f"{m} 離線 {_age(r['age_s'])}")
        else:
            cells.append(f"{m} 未回報")
    return cells


def render_line(agg: dict | None, now: float | None = None) -> str:
    if not agg or not agg.get("hosts"):
        return ""
    return SEP.join(build_cells(agg, now))


def line() -> str:
    return render_line(_load(FLEET, None))


def refresh_if_stale(now: float | None = None, stale_s: int = STALE_S, spawn=None) -> bool:
    """Start one detached, windowless `tick --force` when fleet.json is older than stale_s; True when one was started.

    Called by the Stop waiter (f1s_live.py wait), so the band follows the work without a rider: a turn ends, the numbers
    are recomputed in the background (a local transcript scan, zero model tokens). Fail-open; never raises."""
    try:
        now = now or time.time()
        try:
            age = now - FLEET.stat().st_mtime
        except OSError:
            age = stale_s + 1
        stamps = _load(OUT / "stamps.json", {})
        if age < stale_s or now - float(stamps.get("refresh_started") or 0) < stale_s:
            return False
        stamps["refresh_started"] = now
        _save(OUT / "stamps.json", stamps)
        exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe") if os.name == "nt" else sys.executable
        if not os.path.exists(exe):
            exe = sys.executable
        argv = [exe, str(Path(__file__).resolve()), "tick", "--force"]
        hx = Path(__file__).with_name("rust") / "target" / "deploy" / "hub.exe"  # GB-5 2026-12-17: tick runs in Rust
        if hx.is_file():
            argv = [str(hx), "usage", "tick", "--force"]
        (spawn or subprocess.Popen)(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=NO_WINDOW | 0x00000008 if os.name == "nt" else 0, close_fds=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def presence_tick() -> str:
    """Write the device presence record through hub.exe presence tick when hub.exe exists on this box; skipped silently when it does not."""
    p = Path(__file__).with_name("rust") / "target" / "deploy" / "hub.exe"
    if not p.is_file():
        return "absent"
    try:
        r = subprocess.run([str(p), "presence", "tick"], capture_output=True,
                           timeout=120, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW if os.name == "nt" else 0)
        return "ok" if r.returncode == 0 else "rc%d" % r.returncode
    except (OSError, subprocess.SubprocessError) as exc:
        return type(exc).__name__


def tick(force: bool = False, now: float | None = None, with_presence: bool = True) -> dict:
    now = now or time.time()
    here = this_host()
    records = {m: None for m in MACHINES}
    records.update({k: v for k, v in carrier_records().items() if k in MACHINES})
    mine = own(now, force=force)
    records[here] = mine
    sk = drive_record("sethchou") if here != "sethchou" else None
    if sk:
        records["sethchou"] = sk
    agg = aggregate(records, now)
    _save(FLEET, agg)
    result = {"ok": True, "line": render_line(agg), "own_tokens": mine["tokens"], "fresh": agg["fresh"]}
    if with_presence:
        result["presence"] = presence_tick()
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("tick")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    sub.add_parser("line")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    if a.cmd == "tick":
        print(json.dumps(tick(a.force), ensure_ascii=False))
    elif a.cmd == "line":
        print(line())
    else:
        agg = _load(FLEET, {})
        if a.json:
            print(json.dumps(agg, ensure_ascii=False, indent=1))
        else:
            print(render_line(agg) or "UNKNOWN: no fleet.json yet (run tick)")
            for m in order(agg) if agg else []:
                r = agg["hosts"][m]
                print(f"  {m:9s} {r['state']:8s} tokens={r['tokens']} age={_age(r['age_s']) or '-'} by_model={r['by_model']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
