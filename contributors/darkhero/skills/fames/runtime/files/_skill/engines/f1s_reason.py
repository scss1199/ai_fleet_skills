#!/usr/bin/env python3
"""f1s_reason.py — one standing reasoning loop for F1S, held by one curator conversation.

Operator 2026-11-12: 「這個對話建立一個持續且動態的推理來處理讀進來的和各cwd執行後的回饋來動態升級整個f1s
去蕪存菁 適應環境 平行分工 善用工具 精準能耗」.

The mechanical loops already exist (f1s_control per seat, f1s_apply for articles, f1s_fanout for self-reviews,
f1s_prune / f1s_reuse, f1s_parallel, f1s_waste, f1s_posture).  What had no owner was the judgment across them: nobody
read the five numbers side by side, and an upgrade that moved nothing stayed shipped.  This engine adds no model call:

  brief    the five axes as numbers read from those ledgers (now, at the last cycle, the move), what came in since
           (article techniques for the curator, what each cwd answered after executing), and a verdict on every
           earlier decision: its metric moved the right way = keep, it did not = remove or retry
  decide   record one decision of the current cycle with the metric that will judge it
  close    snapshot the numbers; the next brief judges this cycle against them
  due      the brief as a wake text for the pinned conversation, only when enough new material came in and never
           more often than EVERY_S (a wake is paid tokens: the curator's own top waste cause on 2026-11-12 was wake)
  pin      name the conversation that holds the loop

State: _registry/f1s-reason.json (read back by brief, due and f1s_live.reason_due).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HUB = Path(os.environ.get("AI_WORKSPACE") or HERE.parents[1])
REG = HUB / "_registry"
STATE = REG / "f1s-reason.json"
CURATOR = "ai_darkhero"
EVERY_S = 6 * 3600.0          # at most one wake per this long
PIN_S = 24 * 3600.0           # the pinned conversation has this long; then any idle curator chat takes the brief
MIN_NEW = 3                   # new feedback items that justify a wake (one "cannot" is enough)
CYCLES_KEEP = 30
FANOUT_LAST = 12              # ships whose answers still count as current feedback
# axis -> {metric: direction a good change moves it}
AXES = {
    "prune": {"dead": "down", "duplicates": "down", "junk": "down", "no_reader": "down", "untested_core": "down"},
    "adapt": {"fanout_open": "down", "fanout_cannot": "down", "techniques_new": "down", "cold_gaps": "down"},
    "parallel": {"free_units": "up", "free_seats": "up", "solo_seats": "down", "sub_judge_m": "down"},
    "tools": {"reads_per_turn": "down", "big_chars_k": "down"},
    "energy": {"paid_m": "down", "wake_share": "down", "cold_share": "down", "sleep_cpu_pct": "up"},
}
NAMES = {"prune": "去蕪存菁", "adapt": "適應環境", "parallel": "平行分工", "tools": "善用工具", "energy": "精準能耗"}


def _read(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {} if default is None else default


def _apply_ledger(path: Path) -> dict:
    """f1s-apply.json is a base file plus a journal: f1s_apply.read_ledger sees both, a bare read misses the newest rows."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    try:
        import f1s_apply
        return f1s_apply.read_ledger(str(path))
    except ImportError:
        return _read(path)


def load() -> dict:
    doc = _read(STATE)
    doc.setdefault("schema", "f1s-reason/1")
    doc.setdefault("cycles", [])
    doc.setdefault("open", [])
    return doc


def save(doc: dict) -> None:
    tmp = STATE.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATE)


# ------------------------------------------------------------------ the five axes
def numbers(reg: Path | None = None) -> dict:
    """Every axis metric from the ledgers the other engines already keep; a ledger that is missing gives None."""
    reg = reg or REG
    out: dict = {a: dict.fromkeys(m) for a, m in AXES.items()}
    prune = _read(reg / "f1s-prune.json").get("cwds") or {}
    if prune:
        for key in ("dead", "duplicates"):
            out["prune"][key] = sum(int((c.get("code") or {}).get(key) or 0) for c in prune.values())
    last = _read(reg / "f1s-reuse.json").get("last") or {}
    for key in ("junk", "no_reader", "untested_core"):
        if key in last:
            out["prune"][key] = last[key]
    versions = _read(reg / "f1s-fanout.json").get("versions") or {}
    if versions:
        recent = sorted(versions.values(), key=lambda v: float(v.get("shipped_at") or 0))[-FANOUT_LAST:]
        states = [str(o.get("state")) for v in recent for o in (v.get("orders") or {}).values() if o.get("n")]
        out["adapt"]["fanout_open"] = states.count("open")
        out["adapt"]["fanout_cannot"] = states.count("cannot")
    techs = _apply_ledger(reg / "f1s-apply.json").get("techniques") or {}
    if techs:
        out["adapt"]["techniques_new"] = sum(1 for t in techs.values() if t.get("seat") == CURATOR and t.get("status") == "new")
    seats = _read(reg / "f1s-waste.json").get("seats") or {}
    if seats:
        rows = list(seats.values())
        paid = sum(float(r.get("w") or 0) for r in rows)
        turns = sum(int(r.get("turns") or 0) for r in rows)
        out["parallel"]["free_units"] = sum(int(r.get("free_units") or 0) for r in rows)
        out["parallel"]["free_seats"] = sum(1 for r in rows if int(r.get("free_units") or 0) > 0)
        out["parallel"]["solo_seats"] = sum(1 for r in rows if solo(r))
        out["parallel"]["sub_judge_m"] = round(sum(float(r.get("sub_opus") or 0) for r in rows) / 1e6, 1)
        out["tools"]["reads_per_turn"] = round(sum(int(r.get("read_calls") or 0) for r in rows) / turns, 2) if turns else None
        out["tools"]["big_chars_k"] = round(sum(int(r.get("big_chars") or 0) for r in rows) / 1000)
        out["energy"]["paid_m"] = round(paid / 1e6, 1)
        if paid:
            wake = sum(float(w.get("w") or 0) for r in rows for w in (r.get("wake") or {}).values())
            out["energy"]["wake_share"] = round(wake / paid, 3)
            out["energy"]["cold_share"] = round(sum(float(r.get("cold") or 0) for r in rows) / paid, 3)
    ready_rows = (_read(reg / "f1s-reason.json").get("ready") or {}).get("seats") or {}
    if ready_rows:
        out["adapt"]["cold_gaps"] = sum(len(r.get("gaps") or []) for r in ready_rows.values())
    samples = [s for s in (_read(reg / "f1s-posture.json").get("samples") or []) if len(s) >= 3 and s[1] == "sleep"]
    if samples:
        out["energy"]["sleep_cpu_pct"] = round(sum(float(s[2]) for s in samples) / len(samples), 1)
    return out


def moved(direction: str, before, after) -> str:
    """improved / worse / unchanged / unknown for one metric."""
    if before is None or after is None:
        return "unknown"
    if after == before:
        return "unchanged"
    return "improved" if (after < before) == (direction == "down") else "worse"


# ------------------------------------------------------------------ cold start and delegation per cwd
MEM_LINK = re.compile(r"\]\(([^)#]+\.md)\)")
PARK_STALE_D = 14.0
JUDGE_AFTER_S = 24 * 3600.0    # a change that has not moved its metric yet is not a failed change before the ledgers refresh
SOLO_TURNS = 10


def solo(row: dict) -> bool:
    """A cwd whose main conversation did every step itself: enough turns to judge, no subagent, no free-pool unit."""
    return (int(row.get("turns") or 0) >= SOLO_TURNS and not int(row.get("agent_calls") or 0)
            and not int(row.get("free_units") or 0))


def ready_seat(seat: str, hub: Path, projects: Path, audit: dict, waste: dict, now: float) -> dict:
    """What a brand-new conversation in this cwd would not know, and whether its main conversation delegates.

    Reel DfkA6PwRbve (2026-11-12): about-me file, second brain, one project per area, tools connected, skills that get used.
    Reel DfTNKQjS8oJ (2026-11-12): the main conversation judges and plans, cheaper workers execute in parallel, a worker
    that did not write a change checks it.  Both reels set this up by hand once; here it is mechanical checks per cwd,
    re-measured every cycle, so an order goes only to the cwd whose number says so."""
    cwd, gaps = hub / seat, []
    intake = cwd / ".claude" / "skills" / "f1s-intake" / "SKILL.md"
    try:
        me = "抽象輸入展開" in intake.read_text(encoding="utf-8", errors="replace")
    except OSError:
        me = False
    if not me:
        gaps.append("me: f1s-intake section 6 (operator profile route) is not installed in this cwd")
    mem = projects / ("C--" + str(cwd)[3:].replace("\\", "-").replace("/", "-").replace("_", "-")) / "memory"
    files = ({p.name for p in mem.glob("*.md")} - {"MEMORY.md"}) if mem.is_dir() else set()
    try:
        linked = set(MEM_LINK.findall((mem / "MEMORY.md").read_text(encoding="utf-8", errors="replace")))
    except OSError:
        linked = None
    chats = int(((audit.get("seats") or {}).get(seat) or {}).get("sessions") or 0)
    if linked is None and (files or chats >= 5):
        gaps.append("brain: no MEMORY.md index" if files else f"brain: {chats} conversations and nothing remembered")
    elif linked is None:
        pass
    else:
        dead, orphan = sorted(linked - files), sorted(files - linked)
        if dead:
            gaps.append(f"brain: {len(dead)} index line(s) point at a missing file ({dead[0]})")
        if orphan:
            gaps.append(f"brain: {len(orphan)} memory file(s) not in the index ({orphan[0]})")
    try:
        spec = "Outcome" in (cwd / "AGENTS.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        spec = False
    if not spec:
        gaps.append("project: AGENTS.md has no Outcome / Verification contract")
    ages = []                      # a new chat resumes from the park file or the AGC compact, whichever is newer
    for state in (hub / "_logs" / "park" / f"{seat}.md", hub / "_registry" / "agc-compact" / f"{seat}.md"):
        try:
            ages.append(round((now - state.stat().st_mtime) / 86400, 1))
        except OSError:
            pass
    park_d = min(ages) if ages else None
    if park_d is None or park_d > PARK_STALE_D:
        gaps.append(f"project: resume state {'missing' if park_d is None else f'{park_d} d old'} (park file and AGC compact)")
    settings = _read(cwd / ".claude" / "settings.json")
    allow = len(((settings.get("permissions") or {}).get("allow")) or [])
    if not settings:
        gaps.append("tools: no .claude/settings.json")
    row = (audit.get("seats") or {}).get(seat) or {}
    loads, sessions = sum((row.get("skill_loads") or {}).values()), int(row.get("skill_measured_sessions") or 0)
    skills_dir = cwd / ".claude" / "skills"
    installed = sum(1 for _ in skills_dir.glob("*/SKILL.md")) if skills_dir.is_dir() else 0
    if sessions >= 5 and loads == 0:
        gaps.append(f"skills: {installed} installed, 0 loaded in {sessions} conversations")
    w = (waste.get("seats") or {}).get(seat) or {}
    turns = int(w.get("turns") or 0)
    if solo(w):
        gaps.append(f"delegate: {turns} turns, 0 subagents and 0 free-pool units; the main conversation does every step "
                    f"({round(int(w.get('read_calls') or 0) / turns, 1)} reads per turn)")
    sub_judge, sub_other = float(w.get("sub_opus") or 0), float(w.get("sub_other") or 0)
    if sub_judge > 1e6 and sub_judge > sub_other:
        gaps.append(f"delegate: subagents ran on the judgment model ({round(sub_judge / 1e6, 1)}M vs {round(sub_other / 1e6, 1)}M "
                    "on a cheaper one); execution belongs on the cheaper model")
    return {"gaps": gaps, "memories": len(files), "park_days": park_d, "allow": allow, "skills": installed,
            "skill_loads": loads, "sessions": sessions, "turns": turns, "agent_calls": int(w.get("agent_calls") or 0),
            "free_units": int(w.get("free_units") or 0)}


def ready(seats: list[str] | None = None, hub: Path | None = None, projects: Path | None = None, now: float | None = None,
          write: bool = True) -> dict:
    """Every live cwd checked at once (threads; no model call); the gap count is the adapt axis metric cold_gaps."""
    from concurrent.futures import ThreadPoolExecutor
    hub, now = hub or HUB, time.time() if now is None else now
    projects = projects or Path.home() / ".claude" / "projects"
    if seats is None:
        import f1s_fanout
        seats = sorted(set(f1s_fanout.live_seats()) | {CURATOR})
    reg = REG if hub == HUB else hub / "_registry"
    audit, waste = _read(reg / "f1s-transcript-audit.json"), _read(reg / "f1s-waste.json")
    with ThreadPoolExecutor(8) as pool:
        rows = dict(zip(seats, pool.map(lambda s: ready_seat(s, hub, projects, audit, waste, now), seats)))
    out = {"at": now, "seats": rows}
    if write:
        doc = load()
        doc["ready"] = out
        save(doc)
    return out


# ------------------------------------------------------------------ what came in
def feedback(since: float, reg: Path | None = None) -> list[dict]:
    """What each cwd said after executing, and what was read in for the curator, newer than `since`."""
    reg = reg or REG
    items: list[dict] = []
    for version, rec in (_read(reg / "f1s-fanout.json").get("versions") or {}).items():
        for seat, row in (rec.get("orders") or {}).items():
            at = row.get("answered_at")
            if isinstance(at, str):
                try:
                    at = time.mktime(time.strptime(at[:19], "%Y-%m-%dT%H:%M:%S"))
                except ValueError:
                    at = None
            if not row.get("n") or not at or float(at) <= since or row.get("state") not in ("done", "cannot", "closed", "answered"):
                continue
            changed = {k: v for k, v in (row.get("counts") or {}).items() if isinstance(v, list) and len(v) == 2 and v[0] != v[1]}
            if row.get("state") != "cannot" and not changed and not row.get("commits"):
                continue                       # ran the verifier, nothing to change: not material for a decision
            items.append({"kind": "cannot" if row.get("state") == "cannot" else "executed", "seat": seat, "ref": f"{version}#{row['n']}",
                          "at": float(at), "text": (str(row.get("reason") or "") or json.dumps(changed))[:240]})
    for tid, t in (_apply_ledger(reg / "f1s-apply.json").get("techniques") or {}).items():
        if t.get("seat") == CURATOR and t.get("status") == "new" and float(t.get("at") or 0) > since:
            pre = t.get("preread") or {}
            items.append({"kind": "read", "seat": CURATOR, "ref": tid, "at": float(t.get("at") or 0),
                          "text": f"{str(t.get('what') or '')[:160]} [preread {pre.get('verdict', '-')}]"})
    return sorted(items, key=lambda i: i["at"])


# ------------------------------------------------------------------ cycles
def brief(doc: dict | None = None, now: float | None = None, reg: Path | None = None) -> dict:
    doc = load() if doc is None else doc
    now = time.time() if now is None else now
    cur = numbers(reg)
    last = doc["cycles"][-1] if doc["cycles"] else {}
    base = last.get("numbers") or {}
    axes = {}
    for axis, metrics in AXES.items():
        axes[axis] = {m: {"now": cur[axis][m], "last": (base.get(axis) or {}).get(m),
                          "move": moved(d, (base.get(axis) or {}).get(m), cur[axis][m])} for m, d in metrics.items()}
    judged = []
    for cyc in doc["cycles"]:
        for dec in cyc.get("decisions") or []:
            if dec.get("retired"):
                continue
            axis, metric = dec.get("axis"), dec.get("metric")
            verdict = moved(AXES.get(axis, {}).get(metric, "down"), dec.get("baseline"), (cur.get(axis) or {}).get(metric))
            young = now - float(dec.get("at") or cyc.get("at") or 0) < JUDGE_AFTER_S
            judged.append({"cycle": cyc.get("at_iso"), "axis": axis, "change": dec.get("change"), "metric": metric,
                           "baseline": dec.get("baseline"), "now": (cur.get(axis) or {}).get(metric), "verdict": verdict,
                           "act": "keep" if verdict == "improved" else "wait" if verdict == "unchanged" and young
                           else "remove or retry" if verdict in ("unchanged", "worse") else "measure"})
    return {"at": now, "since": float(last.get("at") or 0), "axes": axes, "judged": judged,
            "feedback": feedback(float(last.get("at") or 0), reg), "open_decisions": doc["open"], "session": doc.get("session")}


def decide(axis: str, metric: str, change: str, evidence: str = "", now: float | None = None, reg: Path | None = None) -> dict:
    if axis not in AXES or metric not in AXES[axis]:
        raise SystemExit(f"axis/metric must be one of {json.dumps({a: list(m) for a, m in AXES.items()})}")
    doc = load()
    row = {"axis": axis, "change": change, "metric": metric, "baseline": numbers(reg)[axis][metric], "evidence": evidence,
           "at": time.time() if now is None else now}
    doc["open"].append(row)
    save(doc)
    return row


def retire(change: str) -> int:
    """A judged decision that was removed or replaced stops being judged."""
    doc, n = load(), 0
    for cyc in doc["cycles"]:
        for dec in cyc.get("decisions") or []:
            if dec.get("change") == change and not dec.get("retired"):
                dec["retired"] = True
                n += 1
    save(doc)
    return n


def close(now: float | None = None, reg: Path | None = None) -> dict:
    doc = load()
    now = time.time() if now is None else now
    cyc = {"at": now, "at_iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)), "numbers": numbers(reg),
           "decisions": doc["open"], "feedback_seen": len(feedback(float((doc["cycles"][-1] if doc["cycles"] else {}).get("at") or 0), reg))}
    doc["cycles"] = (doc["cycles"] + [cyc])[-CYCLES_KEEP:]
    doc["open"] = []
    save(doc)
    return cyc


def text(b: dict) -> str:
    """The brief as the short text a conversation reasons from."""
    lines = ["F1S REASON — five axes (now / last cycle / move), then what came in. Decide per axis: one change with the metric "
             "that will judge it (`f1s_reason.py decide`), ship it the usual way, `f1s_reason.py close`."]
    for axis, metrics in b["axes"].items():
        cells = ", ".join(f"{m} {v['now']}" + (f" (was {v['last']}, {v['move']})" if v["last"] is not None else "") for m, v in metrics.items())
        lines.append(f"{NAMES[axis]} {axis}: {cells}")
    for j in b["judged"]:
        if j["act"] not in ("keep", "wait"):
            lines.append(f"JUDGED {j['axis']}/{j['metric']} {j['baseline']} -> {j['now']} ({j['verdict']}): {j['act']} — {str(j['change'])[:120]}")
    for seat, row in sorted(((load().get("ready") or {}).get("seats") or {}).items()):
        for gap in row.get("gaps") or []:
            lines.append(f"CWD {seat}: {gap[:170]}")
    fb = b["feedback"]
    kinds = {k: sum(1 for i in fb if i["kind"] == k) for k in ("cannot", "executed", "read")}
    lines.append(f"IN since last cycle: cannot {kinds['cannot']}, executed with a change {kinds['executed']}, read for the curator {kinds['read']}")
    for i in [i for i in fb if i["kind"] == "cannot"][-4:] + [i for i in fb if i["kind"] == "executed"][-4:] + [i for i in fb if i["kind"] == "read"][-6:]:
        lines.append(f"  {i['kind']} {i['seat']} {i['ref']}: {i['text'][:200]}")
    return "\n".join(lines)


def refresh(now: float | None = None) -> None:
    """Re-run the per-cwd scan when the stored one is older than a wake interval."""
    now = time.time() if now is None else now
    if now - float((load().get("ready") or {}).get("at") or 0) >= EVERY_S:
        ready(now=now)


def due(session_id: str, now: float | None = None, reg: Path | None = None) -> str:
    """The wake text for the conversation that holds the loop, or "" (not pinned to it, too soon, too little new)."""
    doc = load()
    now = time.time() if now is None else now
    pin = str(doc.get("session") or "")
    if not doc.get("enabled", True) or not pin:
        return ""
    last_wake = float(doc.get("woke_at") or 0)
    if last_wake and now - last_wake < EVERY_S:
        return ""
    b = brief(doc, now, reg)
    fb = [i for i in b["feedback"] if i["at"] > last_wake]
    stale = [j for j in b["judged"] if j["act"] == "remove or retry"]
    if len(fb) < MIN_NEW and not any(i["kind"] == "cannot" for i in fb) and not stale:
        return ""
    if pin != session_id and now - float(doc.get("ready_at") or now) < PIN_S:
        if not doc.get("ready_at"):
            doc["ready_at"] = now
            save(doc)
        return ""
    doc.update(woke_at=now, woke_session=session_id, ready_at=None)
    save(doc)
    return text(b)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("brief")
    b.add_argument("--json", action="store_true")
    d = sub.add_parser("decide")
    d.add_argument("axis")
    d.add_argument("metric")
    d.add_argument("change")
    d.add_argument("--evidence", default="")
    r = sub.add_parser("retire")
    r.add_argument("change")
    sub.add_parser("close")
    sub.add_parser("ready")
    p = sub.add_parser("pin")
    p.add_argument("session")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if args.cmd == "brief":
        ready()
        out = brief()
        print(json.dumps(out, ensure_ascii=False, indent=1) if args.json else text(out))
    elif args.cmd == "decide":
        print(json.dumps(decide(args.axis, args.metric, args.change, args.evidence), ensure_ascii=False))
    elif args.cmd == "retire":
        print(retire(args.change))
    elif args.cmd == "ready":
        for seat, row in ready()["seats"].items():
            print(f"{seat:16} gaps {len(row['gaps'])} mem {row['memories']:3} park {row['park_days']} d allow {row['allow']:3} "
                  f"skill loads {row['skill_loads']}/{row['sessions']} chats turns {row['turns']} agents {row['agent_calls']} "
                  f"free {row['free_units']}" + "".join(f"\n    - {g}" for g in row["gaps"]))
    elif args.cmd == "close":
        c = close()
        print(json.dumps({"at": c["at_iso"], "decisions": len(c["decisions"]), "feedback_seen": c["feedback_seen"]}))
    elif args.cmd == "pin":
        doc = load()
        doc.update(session=args.session, enabled=True)
        save(doc)
        print(json.dumps({"session": args.session}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
