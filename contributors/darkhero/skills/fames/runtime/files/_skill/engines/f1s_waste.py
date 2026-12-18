#!/usr/bin/env python3
"""f1s_waste.py -- where each cwd's Claude tokens went, by cause, from its own transcripts at no model cost.

operator 2026-11-03: 「看不同cwd浪費token的原因是什麼?如果是流程就修改流程」「建立無token消耗的機制讓你知道各cwd使用起來的效果」.
Weights are Opus-relative: input 1, cache write 1.25 (5-minute tier) or 2.0 (1-hour tier), cache read 0.1, output 5. A transcript writes one row per content block with
the same usage, so every count is deduped by message id; without that the numbers read about 3x high (2026-11-03).

  subagent   spend inside subagent files, split by whether they ran on Opus
  over_300k  calls whose context was already above the 300K compact window (a session on an old window)
  cold       calls that rewrote 50K+ of cache: a resume after the cache expired, or a compaction
  wake       turns no operator asked for: task notifications, F1S live wakes, Stop hooks
  reads      runs of 8+ read-only calls in a row, what f1s_map.py answers for free; and tool results over 20K chars

    python f1s_waste.py measure [--days 7]   scan and write _registry/f1s-waste.json (one file, overwritten)
    python f1s_waste.py status [--seat S]    the table, from that file
Each measure keeps the previous totals as `before`, so the next read shows whether a cause moved.
"""
from __future__ import annotations

import argparse
import collections
import glob
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import curator_orders as orders  # noqa: E402
import f1s_parallel  # noqa: E402
from _paths import ENGINES, REGISTRY  # noqa: E402

STATE = Path(REGISTRY) / "f1s-waste.json"
PROJECTS = Path.home() / ".claude" / "projects"
CONTEXT_CAP = 300_000
COLD_WRITE = 50_000
BIG_RESULT = 20_000
READ_STREAK = 8
READ_TOOLS = {"Read", "Grep", "Glob"}
READ_SHELL = re.compile(r"^\s*(cd\s+\S+\s*(&&|;)\s*)*(cat|head|tail|grep|rg|sed -n|ls|find|wc|git (show|log|diff|status|grep))\b")
# ai_nuwa 2026-11-24: one sub_opus number hid the cause; split subagent spend by role (from the spawn description)
# and count the two in-subagent habits that burned it: inline python parsing JSON, and tail/cat polling.
REVIEW_ROLE = re.compile(r"review|verif|audit|check|critic|judge|審|驗|檢", re.I)
INLINE_JSON = re.compile(r"python[0-9.]*\s+(-I\s+)?-c\b.*json\.load", re.S)
POLL_SHELL = re.compile(r"^\s*(cd\s+\S+\s*(&&|;)\s*)*(tail|cat|Get-Content)\b")
SHIP_SHARE = 0.25       # a cause under this share of a seat's spend is not what to fix there
READ_RUNS_NEXT = 10
FEED_SEATS = 5
FEED_CHARS = 700
CAUSE_NEXT = {"subagent_opus": "子代理預設 Sonnet，判斷才 opus", "over_300k": "舊對話還在 300K 以上，到里程碑 park 開新對話",
              "cold": "快取過期才續，里程碑 park 開新對話", "fat_exec": "交給輕量站執行，或 park 開新對話", "wake": "看喚醒來源，把例行喚醒改掉"}


WEIGHTS = 2                  # weight version: 1 = every cache write at 1.25; 2 = 1-hour tier at 2.0 (2026-11-30). Stored rows carry it.
WRITE_5M, WRITE_1H = 1.25, 2.0


def cache_write_cost(u: dict) -> float:
    """Weighted cache-write tokens of one usage block: 1h tier 2.0, 5m tier 1.25, tokens the tier split does not account for
    (or a transcript with no split at all) 1.25."""
    flat = int(u.get("cache_creation_input_tokens") or 0)
    tiers = u.get("cache_creation")
    if not isinstance(tiers, dict):
        return WRITE_5M * flat
    t5 = int(tiers.get("ephemeral_5m_input_tokens") or 0)
    t1 = int(tiers.get("ephemeral_1h_input_tokens") or 0)
    return WRITE_5M * t5 + WRITE_1H * t1 + WRITE_5M * max(flat - t5 - t1, 0)


def weight_v1(u: dict) -> float:
    """Weight version 1: every cache write at 1.25. Kept so the leverage baseline stays comparable (2026-11-30)."""
    return ((u.get("input_tokens") or 0) + WRITE_5M * (u.get("cache_creation_input_tokens") or 0)
            + 0.1 * (u.get("cache_read_input_tokens") or 0) + 5 * (u.get("output_tokens") or 0))


def weight(u: dict) -> float:
    return ((u.get("input_tokens") or 0) + cache_write_cost(u)
            + 0.1 * (u.get("cache_read_input_tokens") or 0) + 5 * (u.get("output_tokens") or 0))


def size(u: dict) -> int:
    return (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)


STOP_HEAD = re.compile(r"^Stop hook feedback:\s*(?:\[[^\]]*\]:?\s*)?(?:-\s*)?")
STOP_KINDS = (("PROOF", "stop:proof"), ("run-until-done / F1S governs", "stop:orders"), ("run-until-done / F1S 當下閉環", "stop:pinned"),
              ("run-until-done / live capture", "stop:capture"), ("run-until-done", "stop:run_until_done"))
FAT_EXEC = 150_000            # a tool call made while the conversation holds this much re-reads all of it (curator_orders.handoff_line)
CURATOR = "ai_darkhero"
HISTORY_MAX = 12
KINDS = 3                    # schema of the wake classes; a measure taken under another one is no baseline
LAST_GAP_S = 1800             # the measure a change is compared with is at least this old


def wake_kind(text: str) -> str | None:
    t = text.lstrip()
    if "being continued" in t[:200]:
        return None
    if "F1S LIVE" in t[:900]:
        return "live"
    if "Stop hook" in t[:900]:
        # which hook kept the turn going, read from the feedback's own first words (2026-11-14: "stop_hook" was one bucket
        # holding PROOF blocks, run-until-done, open-order nags and pinned-file nags: four different fixes)
        body = STOP_HEAD.sub("", t, count=1)
        return next((kind for mark, kind in STOP_KINDS if body.startswith(mark)), "stop:other")
    if "<task-notification>" in t[:500]:
        return "monitor" if "<summary>Monitor event" in t[:900] else "task_notification"
    if "<side-sessions-event>" in t[:300] or (t.startswith("<system-reminder>") and "you started (local_" in t[:600]):
        return "side_session"
    if t.startswith("Another Claude session sent a message") or "<cross-session-message" in t[:300]:
        # another conversation dispatched this turn (send_message): nobody typed here. 2026-11-14: jci_taipei 8.4M and
        # ai_trader 4.2M in two days ran in 155K+ conversations under this and were counted as operator turns.
        return "session_message"
    return "operator"


def _audit():
    spec = importlib.util.spec_from_file_location("f1s_transcript_audit_waste", os.path.join(ENGINES, "f1s-transcript-audit.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _result_chars(content) -> int:
    """Text only: a pasted image is base64 in the transcript and says nothing about how much was read."""
    if isinstance(content, str):
        return len(content)
    return sum(len(b.get("text") or "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def _is_read_only(block: dict) -> bool:
    name = block.get("name")
    if name in READ_TOOLS:
        return True
    if name in ("Bash", "PowerShell"):
        return bool(READ_SHELL.match(str((block.get("input") or {}).get("command") or "")))
    return False


def model_family(model: str) -> str:
    m = (model or "").lower()
    return next((f for f in ("fable", "opus", "sonnet", "haiku") if f in m), "other")


def new_row() -> dict:
    return {"w": 0.0, "calls": 0, "main": 0.0, "sub_opus": 0.0, "sub_opus_24h": 0.0, "sub_other": 0.0, "sub_calls": 0, "over_300k": 0.0, "cold": 0.0, "cold_calls": 0,
            "wake": {}, "resume": {"n": 0, "w": 0.0}, "thrash": {"n": 0, "w": 0.0}, "fat_exec": 0.0, "fat_calls": 0, "read_runs": 0, "read_calls": 0, "big_results": 0, "big_chars": 0, "big_by_tool": {}, "agent_calls": 0, "turns": 0, "by_model": {},
            "sub_role": {}, "sub_inline_json": 0, "sub_poll": 0, "w1": 0.0, "fat_exec1": 0.0}


def sub_role(path: str) -> str:
    """review or build, from the subagent's sibling .meta.json description; unknown when there is none."""
    try:
        with open(path[:-len(".jsonl")] + ".meta.json", encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return "unknown"
    return "review" if REVIEW_ROLE.search(str(meta.get("description") or "")) else "build"


THRASH_N, THRASH_S = 3, 1800    # order ai_darkhero#25: >=3 auto compactions in 30 min


def _epoch(ts: str) -> float:
    try:
        return time.mktime(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return 0.0


def scan_file(path: str, row: dict, since: str, is_sub: bool, recent: str = "") -> None:
    role = sub_role(path) if is_sub else ""
    seen: dict[str, dict] = {}
    stamps: dict[str, str] = {}
    models: dict[str, str] = {}
    names: dict[str, str] = {}
    timeline: list[tuple[str, str]] = []
    tooled: set = set()
    run = 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"timestamp"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if (d.get("timestamp") or "") < since:
                continue
            kind, msg = d.get("type"), d.get("message") or {}
            if kind == "assistant":
                mid = msg.get("id")
                if msg.get("usage") and mid:
                    if mid not in seen:
                        timeline.append(("a", mid))
                    seen[mid], models[mid] = msg["usage"], str(msg.get("model") or "")
                    stamps[mid] = d.get("timestamp") or ""
                for b in msg.get("content") or []:
                    if not (isinstance(b, dict) and b.get("type") == "tool_use"):
                        continue
                    tooled.add(mid)
                    names[b.get("id") or ""] = b.get("name") or "?"
                    row["agent_calls"] += b.get("name") in ("Agent", "Task")
                    if is_sub and b.get("name") in ("Bash", "PowerShell"):
                        cmd = str((b.get("input") or {}).get("command") or "")
                        row["sub_inline_json"] = row.get("sub_inline_json", 0) + bool(INLINE_JSON.search(cmd))
                        row["sub_poll"] = row.get("sub_poll", 0) + bool(POLL_SHELL.match(cmd))
                    if _is_read_only(b):
                        run += 1
                        row["read_calls"] += 1
                        row["read_runs"] += run == READ_STREAK
                    else:
                        run = 0
            elif kind == "user":
                content = msg.get("content")
                blocks = content if isinstance(content, list) else []
                for b in blocks:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        chars = _result_chars(b.get("content"))
                        if chars >= BIG_RESULT:
                            tool = names.get(b.get("tool_use_id") or "", "?")
                            row["big_results"] += 1
                            row["big_chars"] += chars
                            row["big_by_tool"][tool] = row["big_by_tool"].get(tool, 0) + chars
                text = content if isinstance(content, str) else " ".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
                if text.strip() and not d.get("isSidechain"):
                    found = wake_kind(text)
                    if found:
                        run = 0
                        timeline.append(("u", found))
                    elif not is_sub:
                        timeline.append(("c", d.get("timestamp") or ""))      # a compaction summary: the turn goes on, re-reading what it kept
    current, resumed, thrashing, compacts = None, False, False, []
    for tag, value in timeline:
        if tag == "c":
            resumed = True
            row["resume"]["n"] += 1
            # order ai_darkhero#25: the THRASH_N-th compaction inside THRASH_S is a chat stuck on its context floor
            at = _epoch(value)
            compacts = [t for t in compacts if at - t < THRASH_S] + [at]
            thrashing = at > 0 and len(compacts) >= THRASH_N
            row.setdefault("thrash", {"n": 0, "w": 0.0})["n"] += thrashing
            continue
        if tag == "u":
            current, resumed, thrashing = value, False, False
            if not is_sub:
                row["turns"] += 1
                if value != "operator":
                    w = row["wake"].setdefault(value, {"turns": 0, "w": 0.0})
                    w["turns"] += 1
            continue
        u = seen[value]
        spent = weight(u)
        row["w"] += spent
        spent1 = weight_v1(u)
        row["w1"] = row.get("w1", 0.0) + spent1
        row["calls"] += 1
        fam = model_family(models[value])     # operator 2026-11-06: paid spend per cwd per model (Fable / Opus / Sonnet / Haiku)
        row.setdefault("by_model", {})[fam] = row.setdefault("by_model", {}).get(fam, 0.0) + spent
        if is_sub:
            row["sub_calls"] += 1
            roles = row.setdefault("sub_role", {})
            roles[role] = roles.get(role, 0.0) + spent
            if "opus" in models[value] or "fable" in models[value]:
                row["sub_opus"] += spent
                row["sub_opus_24h"] += spent if stamps.get(value, "") >= recent else 0.0     # is it still going on, or did it stop
            else:
                row["sub_other"] += spent
            continue
        row["main"] += spent
        if size(u) > CONTEXT_CAP:
            row["over_300k"] += spent
        if (u.get("cache_creation_input_tokens") or 0) >= COLD_WRITE:
            row["cold"] += spent
            row["cold_calls"] += 1
        if current and current != "operator":
            row["wake"][current]["w"] += spent
        if resumed:                                      # overlaps the classes above, like cold and over_300k do
            row["resume"]["w"] += spent
            if thrashing:                                # a part of resume, reported apart from it (flat)
                row["thrash"]["w"] += spent
        if value in tooled and size(u) >= FAT_EXEC:
            row["fat_exec"] += spent
            row["fat_exec1"] = row.get("fat_exec1", 0.0) + spent1
            row["fat_calls"] += 1


def _opus_live(row: dict) -> float:
    """Opus subagent spend of a seat that is still spending it: none in the last 24 h means the cause already stopped.
    A measure written before the field existed has no 24 h figure and keeps the whole spend."""
    total = row.get("sub_opus") or 0.0
    return total if row.get("sub_opus_24h", total) > 0 else 0.0


def flat(row: dict) -> dict[str, float]:
    """Every class of avoidable spend of one cwd under one name each; classes overlap (a cold call can be a wake)."""
    out = {"sub_opus": _opus_live(row), "over_300k": row.get("over_300k") or 0.0, "cold": row.get("cold") or 0.0,
           "fat_exec": row.get("fat_exec") or 0.0}
    thrash = (row.get("thrash") or {}).get("w") or 0.0
    out["resume"] = ((row.get("resume") or {}).get("w") or 0.0) - thrash
    out["thrash"] = thrash
    for kind, v in (row.get("wake") or {}).items():
        out["wake:" + kind] = v.get("w") or 0.0
    return out


def causes(row: dict) -> dict[str, float]:
    wake = sum(v["w"] for v in row["wake"].values())
    return {"subagent_opus": _opus_live(row), "subagent_other": row["sub_other"], "over_300k": row["over_300k"], "cold": row["cold"], "wake": wake,
            "fat_exec": row.get("fat_exec") or 0.0}


def top_cause(row: dict) -> str | None:
    found = causes(row)
    name = max(found, key=lambda k: found[k])
    return name if row["w"] and found[name] / row["w"] >= SHIP_SHARE else None


def history_row(seats: dict, at: float, days: int, wv: int = WEIGHTS) -> dict:
    """One non-overlapping window reduced to what the leverage question needs: the curator's spend against the other cwds'.
    A version-2 row also carries the same window under version-1 weights in `v1`, so the baseline stays comparable."""
    row = {"at": at, "days": days, "others_w": 0.0, "others_typed": 0, "others_fat": 0.0, "others_agents": 0, "curator_w": 0.0, "wv": wv}
    v1 = {"others_w": 0.0, "others_fat": 0.0, "curator_w": 0.0}
    for name, r in seats.items():
        w1 = float(r.get("w1", r.get("w")) or 0)
        if name == CURATOR:
            row["curator_w"] += float(r.get("w") or 0)
            v1["curator_w"] += w1
            continue
        woken = sum(int(v.get("turns") or 0) for v in (r.get("wake") or {}).values())
        row["others_w"] += float(r.get("w") or 0)
        v1["others_w"] += w1
        row["others_typed"] += max(int(r.get("turns") or 0) - woken, 0)
        row["others_fat"] += float(r.get("fat_exec") or 0)
        v1["others_fat"] += float(r.get("fat_exec1", r.get("fat_exec")) or 0)
        row["others_agents"] += int(r.get("agent_calls") or 0)
    if wv >= 2:
        row["v1"] = v1
    return row


V2_AFTER = 3                 # rows carrying version-2 numbers before the comparison moves to them


def _view(r: dict, version: int) -> dict | None:
    """The row as it reads under one weight version, or None when it has no such numbers. A row without `wv` is version 1."""
    wv = int(r.get("wv") or 1)
    if version == 1:
        return r if wv == 1 else ({**r, **r["v1"]} if isinstance(r.get("v1"), dict) else None)
    return r if wv >= 2 else None


def leverage(doc: dict) -> dict | None:
    """operator 2026-11-17: is what the curator spends paid back by the other cwds getting cheaper per typed turn?"""
    history = doc.get("history") or []
    if not history:
        return None
    rows = list(history)
    # the live window counts only once it no longer overlaps the newest kept row (measure() keeps rows the same way);
    # before 2026-11-20 it was always added, so up to a whole window of spend and savings was counted twice.
    live_at, live_days = float(doc.get("at") or 0), float(doc.get("days") or 0)
    if not rows or live_at - float(rows[-1].get("at") or 0) >= live_days * 86400:
        rows.append(history_row(doc.get("seats") or {}, live_at, live_days, int(doc.get("weights") or 1)))
    # never two weight versions in one comparison: version 1 across every row (old rows natively, new rows through `v1`)
    # until three rows carry version-2 numbers, then version 2 on those rows only.
    n2 = sum(1 for r in rows if int(r.get("wv") or 1) >= 2)
    version = 2 if n2 >= V2_AFTER else 1
    rows = [v for v in (_view(r, version) for r in rows) if v is not None]
    if not rows:
        return None
    base_i = next((i for i, r in enumerate(rows) if r["others_typed"] > 0), None)
    if base_i is None:
        return None
    base, later = rows[base_i], rows[base_i + 1:]
    base_pt = base["others_w"] / base["others_typed"]
    saved = spent = 0.0
    for r in later:
        # (base_pt - w/t) * t = base_pt*t - w (Lean Fames.F1SMath.saved_window_eq); a window where the others typed
        # nothing still charges the curator's spend (Fames.F1SMath.spent_is_total_curator_spend, fixed 2026-11-20).
        if r["others_typed"] > 0:
            saved += (base_pt - r["others_w"] / r["others_typed"]) * r["others_typed"]
        spent += r["curator_w"]
    now = rows[-1]
    total = now["curator_w"] + now["others_w"]
    fat = lambda r: r["others_fat"] / r["others_w"] if r["others_w"] else 0.0  # noqa: E731
    agents = lambda r: 100.0 * r["others_agents"] / r["others_typed"] if r["others_typed"] else 0.0  # noqa: E731
    return {"version": version, "v2_rows": n2, "baseline_at": base["at"], "windows": len(later), "base_per_typed": base_pt,
            "now_per_typed": now["others_w"] / now["others_typed"] if now["others_typed"] else 0.0,
            "saved": saved, "spent": spent, "paid": saved >= spent and spent > 0,
            "share": now["curator_w"] / total if total else 0.0, "fat_base": fat(base), "fat_now": fat(now),
            "agents_base": agents(base), "agents_now": agents(now)}


def _human(v: float) -> str:
    return f"{v / 1e6:.1f}M" if abs(v) >= 1e6 else f"{v / 1e3:.1f}K" if abs(v) >= 1e3 else f"{v:.1f}"


def leverage_line(doc: dict | None = None) -> str:
    doc = _load() if doc is None else doc
    lev = leverage(doc)
    if lev is None:
        return ""
    since = time.strftime("%Y-%m-%d", time.localtime(float(lev["baseline_at"])))
    head = (f"F1S LEVERAGE ({lev['windows']} windows since {since}): other cwds {_human(lev['now_per_typed'])} per typed turn "
            f"(was {_human(lev['base_per_typed'])}), in-context-over-150K share {lev['fat_now']:.0%} (was {lev['fat_base']:.0%}), "
            f"parallel agent calls {lev['agents_now']:.1f} per 100 typed turns (was {lev['agents_base']:.1f}); "
            f"{CURATOR} spent {_human(lev['spent'])}, the others saved {_human(lev['saved'])} against the baseline: ")
    if lev["paid"]:
        verdict = f"PAID x{lev['saved'] / lev['spent']:.1f}"
        tail = f"; {CURATOR} is {lev['share']:.0%} of this window's fleet spend."
    else:
        ratio = lev["saved"] / lev["spent"] if lev["spent"] > 0 else 0.0
        verdict = f"NOT PAID x{ratio:.1f}"
        tail = ": the curator costs more than it saved; cut its own spend before any new F1S feature."
    marker = f" (v1 weights; v2 after {V2_AFTER - lev['v2_rows']} more windows)" if lev["version"] == 1 else ""
    return head + verdict + marker + tail


def _hub_seat_rows(projects, audit, now, days, recent):
    """GB-5 2026-12-17: measure's transcript scan runs in Rust (hub.exe usage seat-rows; scan_file parity 1007/1007 transcripts).
    The seat of every project is still decided here (audit.seat_of). None means: fall back to the Python scan below."""
    try:
        import subprocess  # noqa: PLC0415
        names = {os.path.basename(p): audit.seat_of(os.path.basename(p)) for p in glob.glob(str(Path(projects) / "*"))}
        tmp = os.path.join(os.path.dirname(os.path.dirname(str(STATE))), "_temp", "f1s-waste-seats.json")
        os.makedirs(os.path.dirname(tmp), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(names, fh, ensure_ascii=False)
        hx = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rust", "target", "deploy", "hub.exe")
        r = subprocess.run([hx, "usage", "seat-rows", "--now", repr(float(now)), "--days", str(days), "--recent", recent, "--seats", tmp],
                           capture_output=True, text=True, encoding="utf-8", timeout=600, stdin=subprocess.DEVNULL,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        doc = json.loads(r.stdout)
        return doc if r.returncode == 0 and isinstance(doc, dict) else None
    except Exception:  # noqa: BLE001
        return None


def measure(days: int = 7, projects: Path = PROJECTS, now: float | None = None) -> dict:
    now = now or time.time()
    cutoff = now - days * 86400
    since = time.strftime("%Y-%m-%dT%H:%M", time.gmtime(cutoff))
    recent = time.strftime("%Y-%m-%dT%H:%M", time.gmtime(now - 86400))
    rows: dict[str, dict] = collections.defaultdict(new_row)
    seats: dict[str, str] = {}
    audit = _audit()
    hub_rows = _hub_seat_rows(projects, audit, now, days, recent) if Path(projects) == PROJECTS else None
    if hub_rows is not None:
        rows.update(hub_rows)
    for project in ([] if hub_rows is not None else glob.glob(str(projects / "*"))):
        files = [(p, False) for p in glob.glob(os.path.join(project, "*.jsonl"))]
        files += [(p, True) for p in glob.glob(os.path.join(project, "*", "subagents", "*.jsonl"))]
        for path, is_sub in files:
            try:
                if os.path.getmtime(path) < cutoff:
                    continue
                name = os.path.basename(project)
                seat = seats.get(name) or seats.setdefault(name, audit.seat_of(name))
                scan_file(path, rows[seat], since, is_sub, recent)
            except OSError:
                continue
    out = {seat: {**{k: round(v, 1) if isinstance(v, float) else v for k, v in r.items()}, "top_cause": top_cause(r)} for seat, r in rows.items() if r["calls"]}
    add_free_units(out, cutoff)
    add_auto_closed(out, cutoff)
    previous = _load()
    if now - float(previous.get("at") or 0) >= days * 86400:      # windows that do not overlap, so a change is a change
        before = {"at": previous.get("at"), "days": previous.get("days"), "weights": previous.get("weights") or 1, "seats": {s: r.get("w") for s, r in (previous.get("seats") or {}).items()},
                  "causes": {s: causes(r) for s, r in (previous.get("seats") or {}).items()},
                  "read_runs": {s: r.get("read_runs") for s, r in (previous.get("seats") or {}).items()}}
    else:
        before = previous.get("before") or {}
    last = previous.get("last") or {}
    if previous.get("seats") and now - float(previous.get("at") or 0) >= LAST_GAP_S:
        last = {"at": previous.get("at"), "kinds": previous.get("kinds"), "weights": previous.get("weights") or 1, "flat": {s: flat(r) for s, r in previous["seats"].items()}}
    history = list(previous.get("history") or [])
    # measure runs about hourly, so "the previous measure is a window old" never happens (before.at stood at 11-08 on 11-17):
    # a row is kept when the previous window no longer overlaps the last one kept.
    kept_at = float(history[-1].get("at") or 0) if history else 0.0
    if previous.get("seats") and float(previous.get("at") or 0) - kept_at >= float(previous.get("days") or days) * 86400:
        history.append(history_row(previous["seats"], previous["at"], previous["days"], int(previous.get("weights") or 1)))
    doc = {"at": now, "days": days, "kinds": KINDS, "weights": WEIGHTS, "seats": out, "before": before, "last": last, "fed_at": previous.get("fed_at"),
           "history": history[-HISTORY_MAX:]}
    _write(doc)
    return doc


def add_free_units(rows: dict, cutoff: float) -> None:
    """How much each seat already handed to free models, and the route that serves it best."""
    tally: dict[str, dict] = {}
    for row in f1s_parallel.ledger_rows(None, cutoff):
        seat = tally.setdefault(str(row.get("seat")), {"free_units": 0, "routes": collections.Counter()})
        if row.get("accepted") is True:
            seat["free_units"] += 1
            route = (row.get("params") or {}).get("route") if isinstance(row.get("params"), dict) else None
            if route:
                seat["routes"][route] += 1
    for name, r in rows.items():
        found = tally.get(name) or {}
        r["free_units"] = found.get("free_units", 0)
        r["free_best"] = found["routes"].most_common(1)[0][0] if found.get("routes") else None


def add_auto_closed(rows: dict, cutoff: float) -> None:
    """Reviews the curator did not have to spend a wake on."""
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(cutoff))
    for name, r in rows.items():
        try:
            r["auto_closed"] = sum(1 for o in orders.load(name)["orders"] if o.get("closed_from") == orders.MECHANICAL and o.get("closed_at", "") >= since)
        except (OSError, ValueError, KeyError):
            r["auto_closed"] = 0


def _write(doc: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE)


def _load() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _next_step(cause: str | None, row: dict) -> str:
    if row["read_runs"] >= READ_RUNS_NEXT and cause != "over_300k":
        return f"連續讀檔 {row['read_runs']} 次：發令用 f1s_map"
    return CAUSE_NEXT.get(cause or "", "")


def feedback(peek: bool = False) -> str:
    """One line per seat worth acting on, after each new measure: what it spent, against the window before, and what to do about
    it. Empty until a new measure, so it costs the prompt nothing in between."""
    doc = _load()
    if not doc.get("seats") or float(doc.get("fed_at") or 0) >= float(doc.get("at") or 0):
        return ""
    prior = doc.get("before") or {}
    before = (prior.get("seats") or {}) if int(prior.get("weights") or 1) == WEIGHTS else {}     # other weights: no "上期" figure
    parts = [f"F1S 各 cwd 用量（{doc['days']} 天，f1s_waste.py status）："]
    for seat, r in sorted(doc["seats"].items(), key=lambda x: -x[1]["w"])[:FEED_SEATS]:
        was = before.get(seat)
        change = f"，上期 {was / 1e6:.1f}M" if was else ""
        step = _next_step(r.get("top_cause"), r)
        parts.append(f"{seat} {r['w'] / 1e6:.1f}M{change}；免費單位 {r.get('free_units', 0)}"
                     + (f"（{r['free_best']}）" if r.get("free_best") else "") + (f"；{step}" if step else "") + "。")
    closed = sum(r.get("auto_closed", 0) for r in doc["seats"].values())
    if closed:
        parts.append(f"令機械收尾 {closed} 張。")
    if not peek:
        doc["fed_at"] = time.time()
        _write(doc)
    return " ".join(parts)[:FEED_CHARS]


def table(doc: dict, seat: str | None = None) -> list[str]:
    lines = ["seat            weightM  sub_opus sub_oth  >300K   cold(n)   wake  reads big_results top_cause"]
    for name, r in sorted((doc.get("seats") or {}).items(), key=lambda x: -x[1]["w"]):
        if seat and name != seat:
            continue
        wake = sum(v["w"] for v in r["wake"].values())
        m = lambda v: f"{v / 1e6:6.1f}"  # noqa: E731
        lines.append(f"{name[:15]:15} {m(r['w'])}  {m(r['sub_opus'])}  {m(r['sub_other'])} {m(r['over_300k'])} {m(r['cold'])}({r['cold_calls']}) {m(wake)} "
                     f"{r['read_runs']:5} {r['big_results']:5} {r.get('top_cause') or '-'}")
        if seat and (r.get("sub_role") or r.get("sub_inline_json") or r.get("sub_poll")):
            roles = " ".join(f"{k} {v / 1e6:.1f}M" for k, v in sorted((r.get("sub_role") or {}).items(), key=lambda x: -x[1]))
            lines.append(f"  subagents by role: {roles or '-'}; inside subagents: inline python json {r.get('sub_inline_json', 0)}, "
                         f"tail/cat polls {r.get('sub_poll', 0)} (use a digest script / Monitor instead)")
    return lines


POOL_LOG = os.path.join(os.path.dirname(str(REGISTRY)), "_logs", "pool-tiers.jsonl")
WATCH_SHARE = {"over_300k": 0.30, "sub_opus": 0.25, "wake": 0.40, "cold": 0.25, "fat_exec": 0.25}


def _pool_24h(now: float, path: str = POOL_LOG) -> dict:
    """Free-pool calls per seat over 24 h from the pool's own log: {seat: [ok, failed]}."""
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if now - float(d.get("t") or 0) > 86400:
                    continue
                r = out.setdefault(str(d.get("seat") or "?"), [0, 0])
                r[0 if d.get("out") == "ok" else 1] += 1
    except OSError:
        pass
    return out


GREW_MIN, GREW_SHARE = 0.3e6, 0.10


def largest_waste(doc: dict) -> str:
    """operator 2026-11-14 「同時監控哪裡浪費token」: the one largest class of avoidable spend (which cwd, which cause, how
    much, up or down since the measure before), and every class that grew since then."""
    seats = doc.get("seats") or {}
    cells = sorted(((v, seat, k) for seat, r in seats.items() for k, v in flat(r).items() if v > 0), reverse=True)
    if not cells:
        return ""
    last = doc.get("last") or {}
    before = last.get("flat") or {}
    known = last.get("kinds") == KINDS and int(last.get("weights") or 1) == WEIGHTS and bool(before)
    v, seat, k = cells[0]
    if known:
        d = v - float((before.get(seat) or {}).get(k) or 0)
        since = time.strftime("%H:%MZ", time.gmtime(float(last.get("at") or 0)))
        change = f"{'up' if d > 0 else 'down'} {abs(d) / 1e6:.1f}M since {since}" if abs(d) >= 0.05e6 else f"flat since {since}"
    else:
        change = "no earlier measure with these classes"
    text = f"LARGEST WASTE {seat} {k} {v / 1e6:.1f}M ({change}); "
    if known:
        grew = []
        for v, seat, k in cells:
            prev = float((before.get(seat) or {}).get(k) or 0)
            if v >= 1e6 and v - prev >= max(GREW_MIN, GREW_SHARE * prev):
                grew.append(f"{seat} {k} +{(v - prev) / 1e6:.1f}M")
        if grew:
            text += "GREW " + ", ".join(grew[:4]) + "; "
    return text + ("classes: fat_exec = tool calls in a context over 150K (hand execution to a lean station), wake:<what started the "
                   "turn> = turns nobody typed, resume = spend after a compaction until the next turn; ")


def watch_line(doc: dict | None = None, now: float | None = None, pool: dict | None = None) -> str:
    """The token watch plus, as an extra line, the leverage line. This reaches only the curator (curator_orders.token_watch);
    a failure in the leverage computation leaves the watch line alone."""
    line = _watch_base(doc, now, pool)
    try:
        extra = leverage_line(doc)
    except Exception:
        return line
    return f"{line}\n{extra}" if line and extra else line or extra


def _watch_base(doc: dict | None = None, now: float | None = None, pool: dict | None = None) -> str:
    """operator 2026-11-06 「讓這個主對話去監控各cwd的付費模型與免費模型的消耗狀態與使用狀態不要遇到上週浪費token的問題」:
    one line for the curator conversation: paid spend per cwd by model, the cause that crosses its share, free-pool use."""
    now = time.time() if now is None else now
    if doc is None:
        try:
            with open(STATE, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            return ""
    seats = doc.get("seats") or {}
    if not seats or now - float(doc.get("at") or 0) > 6 * 3600:
        return ""
    parts, flags = [], []
    total = {}
    for seat, r in sorted(seats.items(), key=lambda kv: -kv[1].get("w", 0)):
        w = float(r.get("w") or 0)
        bm = r.get("by_model") or {}
        for k, v in bm.items():
            total[k] = total.get(k, 0.0) + v
        if len(parts) < 6:
            parts.append("%s %.0fM" % (seat, w / 1e6))
        if w < 3e6:      # 2-day window: under 3M a share is noise
            continue
        wake = sum(x.get("w", 0) for x in (r.get("wake") or {}).values())
        share = {"over_300k": r.get("over_300k", 0) / max(r.get("main", 0), 1), "sub_opus": _opus_live(r) / w,
                 "wake": wake / w, "cold": r.get("cold", 0) / w, "fat_exec": r.get("fat_exec", 0) / w}
        bad = [f"{k} {share[k]:.0%}" for k in WATCH_SHARE if share[k] >= WATCH_SHARE[k]]
        if bad:
            flags.append(f"{seat}: {', '.join(bad)}")
    models = ", ".join("%s %.0fM" % (k, v / 1e6) for k, v in sorted(total.items(), key=lambda kv: -kv[1]) if v >= 1e6) or "UNKNOWN"
    pool = _pool_24h(now) if pool is None else pool
    free = ", ".join("%s %d/%d" % (s, ok, ok + bad) for s, (ok, bad) in sorted(pool.items(), key=lambda kv: -sum(kv[1]))[:5]) or "0 calls"
    line = (f"TOKEN WATCH ({doc.get('days', 7)}d, Opus-relative): {largest_waste(doc)}paid by model {models}; top cwd {'; '.join(parts)}. "
            f"Free pool 24h ok/all: {free}.")
    if flags:
        line += (" OVER SHARE — " + "; ".join(flags[:6]) + " (over_300k>30% = move the seat to a new chat / AGC park; sub_opus>25% = "
                 "subagents on Opus, set them to Sonnet; wake>40% = idle wakes, check its orders; cold>25% = cache misses; fat_exec>25% = hand execution to a lean station or park and open a new chat).")
    return line


def _hub_measure(days):
    """GB-5 2026-12-17: the whole measure runs in Rust (hub.exe usage measure; state file byte-identical). None = Python fallback."""
    try:
        import subprocess  # noqa: PLC0415
        hx = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rust", "target", "deploy", "hub.exe")
        r = subprocess.run([hx, "usage", "measure", "--days", str(days)], capture_output=True, timeout=900, stdin=subprocess.DEVNULL,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        return _load() if r.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("measure")
    m.add_argument("--days", type=int, default=7)
    s = sub.add_parser("status")
    s.add_argument("--seat")
    sub.add_parser("watch")
    a = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if a.cmd == "watch":
        print(watch_line() or "TOKEN WATCH — no fresh measure (run: f1s_waste.py measure)")
        return 0
    doc = (_hub_measure(a.days) or measure(a.days)) if a.cmd == "measure" else _load()
    print("\n".join(table(doc, getattr(a, "seat", None))))
    if leverage_line(doc):
        print(leverage_line(doc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
