#!/usr/bin/env python3
"""f1s_control.py -- the curator's closed loop over every cwd.

operator 2026-11-02: 「不該讓所有cwd包含你自己產生一堆沒用的中間檔 … 瑣碎小任務讓免費模型平行跑 你負責拆解任務並統籌他們的結果
並能夠自適應動態控制所有cwd並動態拿到回饋」. The parts existed (f1s_parallel lanes, curator orders, live wake); nothing measured
each seat, told it what to change, or checked that the number moved. On 2026-11-02 the fleet's ledger had 39 rows while
the fleet made 140,008 new files in 14 days.

  measure  one row per seat: new files (14 d and 3 d, by top directory), turns and tool calls (f1s-transcript-audit),
           free-pool units accepted on real work (f1s_parallel ledger; task classes starting probe- never count).
  decide   a seat over a limit gets ONE complete-prompt order (curator_orders), biggest gap first, up to the budget.
  feedback the next tick re-measures. Number moved: order closed and that seat's limit tightened. Not moved: reopened once
           with the numbers, then held and listed as stuck for the curator. A reasoned `cannot` raises the limit.
           The budget follows the verdicts, so a loop that is not working spends less.

  python f1s_control.py status          # the table, writes nothing
  python f1s_control.py tick [--apply] [--force]

State: _registry/f1s-control.json (`enabled` is the kill switch; `host` is the box that runs it). Stat only: no file
content is read, quant and fracdigi are never walked. The tick rides the f1s-evolve rider, 20 h throttle.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import stat
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _projects  # noqa: E402
import curator_orders as orders  # noqa: E402
import f1s_audit as audit  # noqa: E402
import f1s_live as live  # noqa: E402
import f1s_parallel as parallel  # noqa: E402
import f1s_station as station  # noqa: E402
import f1s_window as window  # noqa: E402
from _paths import COMMON, ENGINES  # noqa: E402

HUB = Path(COMMON)
STATE = HUB / "_registry" / "f1s-control.json"
AUDIT = HUB / "_registry" / "f1s-transcript-audit.json"
NW = 0x08000000 if os.name == "nt" else 0
THROTTLE_S = 20 * 3600
WASTE_DAYS = 3
WINDOW_D, RECENT_D = 14, 3
SCAN_BUDGET_S = 25
RESIDUE_PER_DAY = 100.0     # new files per day, 14-day average
DELEGATE_TOOL_CALLS = 500   # below this a seat has too little work to split
DELEGATE_UNITS = 5          # real accepted free-pool units expected
DELEGATE_GAP_CAP = 5.0      # a busy seat is not a worse seat: file output decides the order, not tool-call volume
VERDICT_DELAY_S = RECENT_D * 86400
HOLD_CANNOT_S = 30 * 86400
HOLD_STUCK_S = 14 * 86400
COOLDOWN_S = 7 * 86400
MAX_REOPENS = 1
EXEMPT = {"ai_accountancy", "fracdigi"}  # handed off, vault red line
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "env", "quant", "_delete", "_secrets", "secrets", "site-packages",
             ".claude", ".cursor", ".agents", ".next", ".open-next", "dist", "build"}
# Scratch a seat keeps outside its cwd: 108,443 files in ai_nuwa's D: tree were invisible here until 2026-11-03.
OFF_TREE = {"ai_nuwa": (r"D:\ai_character\work",), "ai_theater": (r"Q:\_subtitle", r"Q:\_delete\_subtitle_work")}


RIDER_RUNS = HUB / "_registry" / "hubclock-runs.jsonl"
RIDER_TAIL_BYTES = 64 * 1024 * 1024
RIDER_POWER_W = 260.0   # past hubclock_learn's 250 W combined cap: a queue fix must not spend what the cap protects
HOSTS = HUB / "_registry" / "hosts.json"
TRANSCRIPTS = Path.home() / ".claude" / "projects"


def _is_junction(path: str) -> bool:
    try:
        return os.path.islink(path) or os.lstat(path).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT   # 3.11-safe
    except (OSError, AttributeError):
        return os.path.islink(path)


def _top_key(path: str, seat_dir: Path, extra: tuple) -> str:
    p = Path(path)
    for root in extra:
        if p.is_relative_to(root):
            return "/".join((Path(root).as_posix(), *p.relative_to(root).parts[:2][:-1]))
    return "/".join(p.relative_to(seat_dir).parts[:3][:-1]) or "."


def churn(seat_dir: Path, now: float, extra: tuple = ()) -> dict:
    """New files by top directory. Skill copies and worktrees are delivery, not output; a junction is someone else's tree
    (ai_career's Chrome profile counted as 19,634 files in the first scan)."""
    cut, recent = now - WINDOW_D * 86400, now - RECENT_D * 86400
    total, last3, top = 0, 0, {}
    stack, deadline = [str(seat_dir), *(str(r) for r in extra)], time.monotonic() + SCAN_BUDGET_S
    while stack and time.monotonic() < deadline:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        if e.name not in SKIP_DIRS and not _is_junction(e.path):
                            stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        born = e.stat().st_ctime
                        if born >= cut:
                            total += 1
                            last3 += born >= recent
                            key = _top_key(e.path, seat_dir, extra)
                            top[key] = top.get(key, 0) + 1
        except OSError:
            continue
    tree = seat_dir / ".claude" / "worktrees"
    return {"new_files": total, "new_recent": last3, "complete": not stack,
            "top": sorted(top.items(), key=lambda kv: -kv[1])[:4],
            "worktrees": sum(1 for _ in tree.iterdir()) if tree.is_dir() else 0}


def free_units(seat: str, since: float | None = None) -> dict:
    """Real work on the engine lanes: probe- classes are the curator's own tests and never count as adoption."""
    n = accepted = 0
    for row in parallel.ledger_rows(seat, since):
        if row.get("lane") in parallel.ENGINE_LANES and not str(row.get("task_class") or "").startswith(parallel.PROBE_PREFIX):
            n += 1
            accepted += row.get("accepted") is True
    return {"units": n, "accepted": accepted}


def _load(path: Path, default):
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, type(default)) else default
    except (OSError, ValueError):
        return default


def load_state() -> dict:
    return {"enabled": True, "host": socket.gethostname().strip().lower(), "budget": 2, "seats": {},
            "verdicts": {"improved": 0, "stuck": 0, "cannot": 0}, **_load(STATE, {})}


def save_state(doc: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, STATE)


def refresh_audit() -> None:
    """The per-seat turn table is incremental (about 30 s); nothing else keeps it fresh."""
    subprocess.run([sys.executable, str(Path(ENGINES) / "f1s-transcript-audit.py"), "run", "--json"], cwd=str(HUB),
                   capture_output=True, creationflags=NW, timeout=900, env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def measure(now: float) -> list[dict]:
    audit = (_load(AUDIT, {}).get("seats") or {})
    cur = orders.curator()
    rows = []
    for seat, meta in sorted(_projects._load().items()):
        seat_dir = HUB / seat
        if seat == cur or seat in EXEMPT or not seat_dir.is_dir():
            continue
        a = audit.get(seat) or {}
        c = churn(seat_dir, now, OFF_TREE.get(seat, ()))
        rows.append({"seat": seat, **c, "per_day": round(c["new_files"] / WINDOW_D, 1),
                     "recent_per_day": round(c["new_recent"] / RECENT_D, 1), "turns": a.get("turns"),
                     "tool_calls": a.get("tool_calls"), **free_units(seat, now - WINDOW_D * 86400)})
    return rows


def gaps(row: dict, seat_state: dict) -> dict:
    """What this seat is over: a ratio per kind, 1.0 = exactly at its limit. Its limit moves with its own history."""
    factor = seat_state.get("factor") or {}
    out = {}
    per_day = row["per_day"] / (RESIDUE_PER_DAY * float(factor.get("residue", 1.0)))
    if per_day >= 1:
        out["residue"] = round(per_day, 2)
    if (row.get("tool_calls") or 0) >= DELEGATE_TOOL_CALLS * float(factor.get("delegate", 1.0)) and row["accepted"] < DELEGATE_UNITS:
        out["delegate"] = min(DELEGATE_GAP_CAP, round(row["tool_calls"] / DELEGATE_TOOL_CALLS, 2))
    return out


def prompt(row: dict, kinds: dict) -> str:
    seat = row["seat"]
    lines = [f"F1S 控制迴圈對 {seat} 的量測（f1s_control.py，14 天）。操作者原話：「不該讓所有cwd包含你自己產生一堆沒用的中間檔 … "
             "瑣碎小任務讓免費模型平行跑 你負責拆解任務並統籌他們的結果」。這不是報告要求，是要這裡的數字變小／變大。", "",
             f"新增檔案 {row['new_files']}（{row['per_day']}/天，近 3 天 {row['recent_per_day']}/天），集中在：" +
             "、".join(f"{d}（{n}）" for d, n in row["top"]) +
             f"。worktrees {row['worktrees']} 個。工具呼叫 {row.get('tool_calls')}、回合 {row.get('turns')}；"
             f"免費池實際接受的單元 {row['accepted']}/{row['units']}。"]
    if "residue" in kinds:
        lines += ["", "【中間檔】對上面每個目錄：", "1. grep 目錄名找到寫它的程式；再找誰讀回（程式讀回才算，人看過一次不算）。",
                  "2. 沒有讀回者：改寫入端，只留結果。每次跑一個檔改成覆寫單一檔或 append 一個檔，暫存放系統 temp 用完即清，下載的原料抽完就丟。",
                  "3. 已存在的這批：能重新產生的用 fleet-residue-quarantine.py 移到 _delete（永久刪除只有操作者能做，別刪）。",
                  "4. 確實是資料、有讀回者：不動，把目錄和讀回者的路徑寫進回覆。", "   改完寫入端跑該處測試。"]
    if "delegate" in kinds:
        lines += ["", "【拆解給免費池】從這個 cwd 最近真正在做的工作裡，挑 3 種重複、瑣碎、結果能用機器驗的小任務（抽取、改寫成固定格式、"
                  "分類、批次摘要、草稿）。至少一批真的跑完：", "   python C:\\ai_workspace\\_skill\\engines\\f1s_parallel.py plan --seat "
                  f"{seat} --goal \"<任務原話>\" --task-class <類別> --units units.json", f"   python C:\\ai_workspace\\_skill\\engines\\f1s_parallel.py run --seat {seat} --plan <ID>",
                  "units.json 每個單元要有 verifier（json_schema / regex / contains / command；做法見 skill token-preflight），"
                  "驗過才併入，判斷留在本對話。units.json 放 temp，不進 repo。被驗證器拒絕的結果照實留在 ledger：allocator 靠它調度。"
                  "只算真工作，類別不可用 probe- 開頭。"]
    lines += ["", "限制：紅線照舊；不新開 .md/.json 報告（內容寫在回覆）；不新增 rider；模型只用免費池或本機模型（A770 可用，經 load_grant）；用 git_smart commit。",
              "驗收（我會重新量，不看自述）：" + "；".join(
                  ([f"新增檔案在 {RECENT_D} 天後低於現在的一半（{round(row['per_day'] / 2, 1)}/天）"] if "residue" in kinds else []) +
                  ([f"ledger 新增至少 {DELEGATE_UNITS} 個被接受的真實單元"] if "delegate" in kinds else [])) + "。",
              f"回覆：python C:\\ai_workspace\\_skill\\engines\\curator_orders.py answer {seat} <本令編號> --evidence <改動的檔或 commit 所在路徑>；"
              "做不到或判定這些都該留：--cannot \"<原因與讀回者路徑>\"。"]
    return "\n".join(lines)


def _title(kinds: dict) -> str:
    names = {"residue": "中間檔減量", "delegate": "瑣碎工作拆給免費池"}
    return "F1S 控制迴圈：" + "＋".join(names[k] for k in kinds)


def verdict(track: dict, row: dict, now: float) -> str:
    """improved / failed / wait for a done order. Residue needs the delay, since old files stay in the window."""
    base = track.get("baseline") or {}
    kinds = track.get("kinds") or {}
    if "residue" in kinds:
        if now - float(track.get("issued") or now) < VERDICT_DELAY_S:
            return "wait"
        if row["recent_per_day"] > float(base.get("per_day") or 0) / 2:
            return "failed"
    if "delegate" in kinds and free_units(row["seat"], float(track.get("issued") or now))["accepted"] < DELEGATE_UNITS:
        return "failed"
    return "improved"


def review(seat: str, track: dict, row: dict, doc: dict, now: float, apply: bool) -> dict | None:
    """Feedback for an order this loop issued; returns the action taken, None when it still waits."""
    try:
        order = next(o for o in orders.load(seat)["orders"] if o.get("n") == track.get("order"))
    except StopIteration:
        track.pop("order", None)
        return None
    status = order.get("status")
    if status == "closed":
        track.pop("order", None)
        track["hold_until"] = now + COOLDOWN_S
        return {"seat": seat, "action": "closed_by_curator"}
    if status == "open":
        return None
    n = track["order"]
    kinds = track.get("kinds") or {}
    factor = track.setdefault("factor", {})
    if status == "cannot":
        if apply:
            orders.close(seat, n, cwd=str(HUB))
            for k in kinds:
                factor[k] = float(factor.get(k, 1.0)) * 2
            doc["verdicts"]["cannot"] += 1
            track.update(hold_until=now + HOLD_CANNOT_S, last="cannot", reason=str((order.get("answer") or {}).get("reason"))[:300])
            track.pop("order", None)
        return {"seat": seat, "action": "cannot", "order": n}
    result = verdict(track, row, now)
    if result == "wait":
        return None
    numbers = f"近 3 天新增 {row['recent_per_day']}/天（發令時 {(track.get('baseline') or {}).get('per_day')}/天），免費池接受 {row['accepted']}。"
    if result == "improved":
        if apply:
            orders.close(seat, n, cwd=str(HUB))
            for k in kinds:
                factor[k] = float(factor.get(k, 1.0)) * 0.7
            doc["verdicts"]["improved"] += 1
            track.update(hold_until=now + COOLDOWN_S, last="improved", reopens=0)
            track.pop("order", None)
        return {"seat": seat, "action": "improved", "order": n, "numbers": numbers}
    if int(track.get("reopens") or 0) < MAX_REOPENS:
        if apply:
            orders.reopen(seat, n, f"重新量過，數字沒動：{numbers}回覆的做法沒打到來源，再查一次寫入端。", cwd=str(HUB))
            track["reopens"] = int(track.get("reopens") or 0) + 1
        return {"seat": seat, "action": "reopened", "order": n, "numbers": numbers}
    if apply:
        orders.close(seat, n, cwd=str(HUB))
        doc["verdicts"]["stuck"] += 1
        track.update(hold_until=now + HOLD_STUCK_S, last="stuck", numbers=numbers, reopens=0)
        track.pop("order", None)
    return {"seat": seat, "action": "stuck", "order": n, "numbers": numbers}


def adapt_budget(doc: dict) -> int:
    """Orders open at once. Operator 2026-11-02 「免費池的派送不夠積極」: 2 open left 9 seats over the limit unmeasured for days.
    A stuck loop still drops to 2 instead of waking every seat."""
    v = doc["verdicts"]
    judged = v["improved"] + v["stuck"]
    if judged < 2:
        return 5
    return 6 if v["improved"] >= v["stuck"] else 2


def _queue_window(rows: list[dict]) -> dict:
    delays = sorted(r["delay"] for r in rows)
    watts = [r["watts"] for r in rows if r["watts"]]
    return {"runs": len(rows), "failed": sum(1 for r in rows if r["failed"]), "delay_h": round(sum(delays) / 3600, 1),
            "delay_mean_s": round(sum(delays) / len(delays), 1) if delays else None,
            "delay_p95_s": delays[math.ceil(0.95 * len(delays)) - 1] if len(delays) >= 20 else None,
            "peak_w": round(max(watts), 1) if watts else None}


def rider_queue(now: float, path: Path = RIDER_RUNS) -> dict:
    """Waiting riders are waste the learner's own simulator overstates, so the number that judges a class change comes from real runs.
    Last 24 h against the 72 h before it. "power" outranks everything: less waiting bought with watts is a loss on this box."""
    recent, before = [], []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - RIDER_TAIL_BYTES))
            lines = fh.read().splitlines()[1:]
    except OSError:
        return {"verdict": "unknown", "why": "no run log"}
    for line in lines:
        try:
            row = json.loads(line)
            age = now - time.mktime(time.strptime(row["dispatched"][:19], "%Y-%m-%dT%H:%M:%S"))
        except (ValueError, KeyError, TypeError):
            continue
        if not 0 <= age < 4 * 86400:
            continue
        ctx = row.get("ctx_end") or {}
        (recent if age < 86400 else before).append({"delay": float(row.get("delay_s") or 0), "failed": row.get("rc") not in (0, None),
                                                    "watts": float(ctx.get("combined_w") or 0)})
    now_w, base = _queue_window(recent), _queue_window(before)
    if not recent or not before:
        verdict = "unknown"
    elif (now_w["peak_w"] or 0) >= RIDER_POWER_W:
        verdict = "power"
    elif now_w["delay_mean_s"] > base["delay_mean_s"] * 1.25:
        verdict = "worse"
    elif now_w["delay_mean_s"] < base["delay_mean_s"] * 0.8:
        verdict = "better"
    else:
        verdict = "flat"
    return {"verdict": verdict, "last_24h": now_w, "prior_72h": base}


def _self_archived(session: str, root: Path = TRANSCRIPTS) -> bool | None:
    """True when the session's own transcript ends on archive_session("self"); None when no transcript is found.
    An archive done from another chat is not in this transcript, so False means "not closed by itself", not "open"."""
    hits = list(root.glob(f"*/{session}.jsonl")) if session else []
    if not hits:
        return None
    last = None
    with open(hits[0], encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if "archive_session" not in line:
                continue
            try:
                blocks = (json.loads(line).get("message") or {}).get("content") or []
            except ValueError:
                continue
            for b in blocks if isinstance(blocks, list) else []:
                name = b.get("name", "") if isinstance(b, dict) and b.get("type") == "tool_use" else ""
                target = str((b.get("input") or {}).get("session_id", "")) if name else ""
                if name.endswith("archive_session") and (target == "self" or session in target):
                    last = not name.endswith("unarchive_session")
    return bool(last)


def task_riders(path: Path = HOSTS, root: Path = TRANSCRIPTS) -> list[dict]:
    """operator 2026-11-06 「hubclock的排程有分固定型與任務型」: a task rider (schedule_type task) runs until its done_when holds,
    then it is unregistered and its task_session archived and harvested (f1s-reverse-learning). Every task rider still in
    hosts.json is an open done_when; `stale` = its session already archived itself while the rider stays armed."""
    doc = _load(path, {})
    out = []
    for host, h in (doc.get("hosts") or {}).items():
        for r in h.get("riders") or []:
            if r.get("schedule_type") != "task" and not r.get("done_when"):
                continue
            closed = _self_archived(str(r.get("task_session") or ""), root)
            out.append({"host": host, "id": r.get("id"), "done_when": r.get("done_when"), "task_session": r.get("task_session"),
                        "session": {True: "archived", False: "open", None: "no transcript"}[closed], "stale": closed is True or not r.get("done_when")})
    return out


def _measure_waste(now: float) -> None:
    """Rides this tick: the per-cwd use the curator's prompt reads, once per window so two measures never overlap.
    GB-5 2026-12-17: the measure is hub.exe usage measure (Rust port of f1s_waste.measure)."""
    try:
        state = Path(ENGINES).parents[1] / "_registry" / "f1s-waste.json"
        try:
            at = float(json.loads(state.read_text(encoding="utf-8")).get("at") or 0)
        except (OSError, ValueError):
            at = 0.0
        if at > now or now - at >= WASTE_DAYS * 86400:
            hub = os.path.join(ENGINES, "rust", "target", "deploy", "hub.exe")
            subprocess.run([hub, "usage", "measure", "--days", str(WASTE_DAYS)], capture_output=True, timeout=1800,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            audit.sweep(WASTE_DAYS, now=now)
    except Exception:  # noqa: BLE001 - a measure must never cost the tick
        pass


def _window(now: float) -> None:
    """Rides this tick once a day: each cwd's auto-compact window follows what its own conversations had to carry."""
    try:
        window.daily(now)
    except Exception:  # noqa: BLE001 - a measure must never cost the tick
        pass


def _station(now: float) -> None:
    """Rides this tick once a day, after the window measure: lean station children on the cwds with bounded work waiting."""
    try:
        station.daily(now)
    except Exception:  # noqa: BLE001 - a day's stations must never cost the tick
        pass


FORMALIZE_EVERY_S = 6 * 3600


def _formalize(now: float, doc: dict) -> None:
    """Axiom's method on F1S (operator 2026-11-09): every 6 h one detached f1s_formalize tick works through up to eight
    prose elements on the free pool + local Lean kernel. No window, outlives the rider, never costs this tick."""
    if now - float(doc.get("last_formalize") or 0) < FORMALIZE_EVERY_S or "PYTEST_CURRENT_TEST" in os.environ:
        return      # a test tick must not start a real free-pool run (2026-11-09: it did, and raced the operator's run)
    doc["last_formalize"] = now
    try:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        argv = [pyw if os.path.isfile(pyw) else sys.executable, str(Path(__file__).with_name("f1s_formalize.py")),
                "tick", "--limit", "8", "--budget-s", "900"]
        subprocess.Popen(argv, cwd=str(HUB), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, creationflags=0x08000000 | 0x00000200)
    except OSError:
        pass


PRUNE_EVERY_S = 24 * 3600


def _prune(now: float, doc: dict) -> None:
    """Backup for the tray's f1s_prune_lane (6 h): when the tray is down, one detached prune tick a day still runs.
    The engine's pid lock keeps the two apart; a test tick never starts one."""
    if now - float(doc.get("last_prune") or 0) < PRUNE_EVERY_S or "PYTEST_CURRENT_TEST" in os.environ:
        return
    doc["last_prune"] = now
    try:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        argv = [pyw if os.path.isfile(pyw) else sys.executable, str(Path(__file__).with_name("f1s_prune.py")), "tick", "--apply", "--orders"]
        subprocess.Popen(argv, cwd=str(HUB), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, creationflags=0x08000000 | 0x00000200)
    except OSError:
        pass


REUSE_EVERY_S = 24 * 3600


def _reuse(now: float, doc: dict) -> None:
    """Operator 2026-11-11: files that were only ever produced go to _delete, files that are reused get strengthened.
    One detached f1s_reuse tick a day (measure every live cwd, quarantine the safe set, refresh the ledger the
    curator line and the seats' prune orders read). The engine's own lock keeps two ticks apart."""
    if now - float(doc.get("last_reuse") or 0) < REUSE_EVERY_S or "PYTEST_CURRENT_TEST" in os.environ:
        return
    doc["last_reuse"] = now
    try:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        argv = [pyw if os.path.isfile(pyw) else sys.executable, str(Path(__file__).with_name("f1s_reuse.py")), "tick", "--apply"]
        subprocess.Popen(argv, cwd=str(HUB), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, creationflags=0x08000000 | 0x00000200)
    except OSError:
        pass


IO_EVERY_S = 6 * 3600


def _io(now: float, doc: dict) -> None:
    """Operator 2026-11-12: every cwd's input/output table, and the refresh sweep in the last 24 h before the plan
    quota resets (f1s_io.py tick: it gates itself on the recorded window, so this only has to knock)."""
    if now - float(doc.get("last_io") or 0) < IO_EVERY_S or "PYTEST_CURRENT_TEST" in os.environ:
        return
    doc["last_io"] = now
    try:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        argv = [pyw if os.path.isfile(pyw) else sys.executable, str(Path(__file__).with_name("f1s_io.py")), "tick"]
        subprocess.Popen(argv, cwd=str(HUB), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, creationflags=0x08000000 | 0x00000200)
    except OSError:
        pass


def _posture() -> None:
    """Keep the night-queue daemon (hk_res.exe posture run: sleep fills the CPU, nap / awake suspends it) alive; a test tick never starts one."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    try:
        subprocess.run([str(HUB / "ai_darkhero/rust/target/deploy/hk_res.exe"), "posture", "ensure"], cwd=str(HUB), timeout=30,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)
    except Exception:  # noqa: BLE001 - the control tick never fails on the night queue
        pass


def _fanout_collect() -> None:
    """Pull every self-review answer back into _registry/f1s-fanout.json (operator 2026-11-09); zero model calls."""
    try:
        import f1s_fanout
        f1s_fanout.collect()
    except Exception:  # noqa: BLE001 - the control tick never fails on the fan-out ledger
        pass


ORPHAN_AFTER_H = 2
ORPHAN_RETRY_H = 6
ORPHAN_PER_TICK = 2
ORPHAN_SKIP = {"quant", "fracdigi", "kyloren_quant", "ai_accountancy"}
ORPHAN_CONFIG = HUB / "_registry" / "run-until-done.json"


def _orphan_switch() -> bool:
    """`live_wake.orphan_station`: default on, false/0 = off; unreadable config leaves it on (fail-open like station_over_k)."""
    try:
        v = (json.loads(ORPHAN_CONFIG.read_text(encoding="utf-8-sig")).get("live_wake") or {}).get("orphan_station", True)
        return bool(v) and str(v).strip().lower() not in ("0", "false", "off", "no")
    except (OSError, ValueError, AttributeError, TypeError):
        return True


def orphan_orders(now: float, hub: Path = HUB) -> list[dict]:
    """Open machine-issued orders no conversation owns, issued at least ORPHAN_AFTER_H ago, oldest first: a seat with no
    idle conversation never reaches f1s_live.station_route, so these waited for the curator (measured 2026-11-17: 10 of 14)."""
    out = []
    for seat in orders._seats_with_orders():
        if seat in ORPHAN_SKIP or not (Path(hub) / seat).is_dir():
            continue
        for o in orders.load(seat)["orders"]:
            if (o.get("status") != "open" or not (o.get("routine") is True or o.get("station") is True) or o.get("ledger") or o.get("reopened_at")
                    or o.get("answer") or orders.owner_of(o) or "self-review" in (o.get("title") or "").lower()
                    or not isinstance(o.get("n"), int)):
                continue
            try:
                issued = time.mktime(time.strptime(o.get("issued_at", ""), "%Y-%m-%dT%H:%M:%S"))
            except ValueError:
                continue
            if now - issued >= ORPHAN_AFTER_H * 3600:
                sf = o.get("station_failures") or {}
                failures = int(sf.get("count") or 0)
                if seat == orders.curator() and str(sf.get("at") or "") < CURATOR_CWD_FIX_AT:
                    failures = 0                     # recorded under the wrong cwd, before the fix
                out.append({"seat": seat, "n": o["n"], "issued": issued, "failures": failures})
    return sorted(out, key=lambda r: r["issued"])


CURATOR_CWD_FIX_AT = "2026-11-17T12:41:00"   # hub commit 32ba8da116


def station_cwd(seat: str) -> str:
    """The curator's own work (_skill, _registry) lies outside its seat folder, so its station starts at the hub root."""
    return str(HUB) if seat == orders.curator() else str(HUB / seat)


SELFREVIEW_EXPIRE_H = 24
SELFREVIEW_PER_TICK = 10
STALE_CLAIM_H = 12
STALE_CLAIM_PER_TICK = 5
STATION_FAIL_MAX = 2
EXPIRE_NOTE = "expired: no conversation of this seat picked it up in 24 h; a later ship orders a new review"


def _stamp(text) -> float | None:
    try:
        return time.mktime(time.strptime(text or "", "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return None


def expirable_selfreviews(now: float) -> list[dict]:
    """Open self-review orders nobody owns or answered, issued at least SELFREVIEW_EXPIRE_H ago, oldest first."""
    out = []
    for seat in orders._seats_with_orders():
        for o in orders.load(seat)["orders"]:
            if (o.get("status") != "open" or o.get("answer") or orders.owner_of(o) or not isinstance(o.get("n"), int)
                    or not (o.get("ledger") or "self-review" in (o.get("title") or "").lower())):
                continue
            issued = _stamp(o.get("issued_at"))
            if issued is not None and now - issued >= SELFREVIEW_EXPIRE_H * 3600:
                out.append({"seat": seat, "n": o["n"], "issued": issued})
    return sorted(out, key=lambda r: r["issued"])


def _expire(now: float, apply: bool) -> list[dict]:
    """Close up to SELFREVIEW_PER_TICK expirable self-reviews through curator_orders.close (the seat has no conversation)."""
    if not apply:
        return []
    done = []
    for r in expirable_selfreviews(now)[:SELFREVIEW_PER_TICK]:
        try:
            orders.close(r["seat"], r["n"], cwd=str(HUB / orders.curator()), note=EXPIRE_NOTE)
            done.append({"seat": r["seat"], "n": r["n"]})
        except Exception:  # noqa: BLE001 - one refused close never costs the tick
            pass
    return done


def stale_claims(now: float) -> list[dict]:
    """Open orders whose claim is at least STALE_CLAIM_H old and whose owner wrote nothing for STALE_CLAIM_H; a station-
    owner has no transcript, so claim age alone decides. Oldest claim first."""
    out = []
    for seat in orders._seats_with_orders():
        for o in orders.load(seat)["orders"]:
            owner = orders.owner_of(o)
            if o.get("status") != "open" or not owner or not isinstance(o.get("n"), int):
                continue
            claimed = _stamp((o.get("owner") or {}).get("at"))
            if claimed is None or now - claimed < STALE_CLAIM_H * 3600:
                continue
            if not owner.startswith(orders.STATION_SESSION) and orders._owner_silent_s(owner, now) < STALE_CLAIM_H * 3600:
                continue
            out.append({"seat": seat, "n": o["n"], "owner": owner, "claimed": claimed})
    return sorted(out, key=lambda r: r["claimed"])


def _release(now: float, apply: bool) -> list[dict]:
    """Release up to STALE_CLAIM_PER_TICK stale claims; the order is unowned afterwards and the orphan step may take it later."""
    if not apply:
        return []
    done = []
    for r in stale_claims(now)[:STALE_CLAIM_PER_TICK]:
        try:
            orders.claim(r["seat"], r["n"], release=True, cwd=str(HUB / r["seat"]), session=r["owner"])
            done.append({"seat": r["seat"], "n": r["n"], "owner": r["owner"][:12]})
        except Exception:  # noqa: BLE001
            pass
    return done


def _orphans(now: float, doc: dict, apply: bool) -> list[dict]:
    """Hand up to ORPHAN_PER_TICK orphan orders (one per seat, none retried within ORPHAN_RETRY_H) to a lean station."""
    if not apply or not _orphan_switch():
        return []
    tried = doc.setdefault("orphan_tried", {})
    for key in [k for k, t in tried.items() if now - float(t) > 7 * 86400]:
        del tried[key]
    handed, seats = [], set()
    for r in orphan_orders(now, HUB):
        key = f"{r['seat']}#{r['n']}"
        if len(handed) >= ORPHAN_PER_TICK:
            break
        if r.get("failures", 0) >= STATION_FAIL_MAX:     # stays in the curator's UNCLAIMED notice
            continue
        if r["seat"] in seats or now - float(tried.get(key) or 0) < ORPHAN_RETRY_H * 3600:
            continue
        tried[key] = now
        seats.add(r["seat"])
        try:
            live.spawn_station(r["seat"], station_cwd(r["seat"]), r["n"])
            handed.append({"seat": r["seat"], "n": r["n"]})
        except Exception:  # noqa: BLE001 - one failed hand-off never costs the tick; the retry window covers it
            pass
    return handed


def tick(apply: bool = False, force: bool = False, now: float | None = None, refresh: bool = True) -> dict:
    now = now or time.time()
    doc = load_state()
    host = socket.gethostname().strip().lower()
    if not doc.get("enabled"):
        return {"ok": True, "skipped": "disabled"}
    if doc.get("host") != host:
        return {"ok": True, "skipped": f"host {host} is not {doc.get('host')}"}
    if apply and not force and now - float(doc.get("last_tick") or 0) < THROTTLE_S:
        handed = _orphans(now, doc, apply)      # the 20 h throttle is for measuring; a 2 h wait must not ride it
        expired, released = _expire(now, apply), _release(now, apply)    # after the orphan step: a released claim waits a tick
        if handed:
            save_state(doc)
        return {"ok": True, "skipped": "throttled", "last": doc.get("last_at"), "orphans": handed, "expired": expired, "released": released}
    if refresh and apply:
        refresh_audit()
        _measure_waste(now)
        _window(now)
        _station(now)
        _formalize(now, doc)
        _prune(now, doc)
        _reuse(now, doc)
        _io(now, doc)
        _posture()
        _fanout_collect()
    rows = measure(now)
    by_seat = {r["seat"]: r for r in rows}
    actions = []
    for seat, track in doc["seats"].items():
        if track.get("order") and seat in by_seat:
            act = review(seat, track, by_seat[seat], doc, now, apply)
            if act:
                actions.append(act)
    doc["budget"] = adapt_budget(doc)
    open_now = sum(1 for t in doc["seats"].values() if t.get("order"))
    candidates = []
    for row in rows:
        track = doc["seats"].get(row["seat"]) or {}
        if track.get("order") or now < float(track.get("hold_until") or 0) or not row["complete"]:
            continue
        kinds = gaps(row, track)
        if kinds:
            candidates.append((sum(kinds.values()), row, kinds))
    candidates.sort(key=lambda c: -c[0])
    for _score, row, kinds in candidates[:max(0, doc["budget"] - open_now)]:
        seat = row["seat"]
        action = {"seat": seat, "action": "issue", "kinds": kinds}
        if apply:
            order = orders.issue(seat, _title(kinds), prompt(row, kinds), cwd=str(HUB))
            track = doc["seats"].setdefault(seat, {})
            track.update(order=order["n"], issued=now, kinds=kinds, baseline={"per_day": row["per_day"], "accepted": row["accepted"]}, reopens=0)
            action["order"] = order["n"]
        actions.append(action)
    handed = _orphans(now, doc, apply)
    expired, released = _expire(now, apply), _release(now, apply)
    if apply:
        doc.update(last_tick=now, last_at=time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)), last_rows=rows, rider_queue=rider_queue(now))
        save_state(doc)
    return {"ok": True, "applied": apply, "budget": doc["budget"], "open": open_now, "actions": actions, "orphans": handed, "expired": expired, "released": released, "rows": rows}


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tick")
    t.add_argument("--apply", action="store_true")
    t.add_argument("--force", action="store_true")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    if a.cmd == "tick":
        out = tick(a.apply, a.force)
        out.pop("rows", None) if a.apply else None
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    out = tick(False, True, refresh=False)
    doc = load_state()
    print(json.dumps({"verdicts": doc["verdicts"], "budget": out.get("budget"), "open": out.get("open"), "would": out.get("actions"),
                      "held": {s: {k: t.get(k) for k in ("last", "hold_until", "reason", "numbers")} for s, t in doc["seats"].items() if t.get("hold_until")},
                      "task_riders": task_riders()},
                     ensure_ascii=False, indent=1))
    now = time.time()
    own = [{"seat": f"(self) {d.name}", **c, "per_day": round(c["new_files"] / WINDOW_D, 1), "recent_per_day": round(c["new_recent"] / RECENT_D, 1), "accepted": 0, "units": 0}
           for d in (HUB / orders.curator(), HUB / "_registry") for c in [churn(d, now)]]   # the curator answers to the same numbers
    for r in sorted((out.get("rows") or []) + own, key=lambda x: -x["new_files"]):
        print(f"{r['seat'][:18]:18s} new {r['new_files']:6d} {r['per_day']:7.1f}/d recent {r['recent_per_day']:7.1f}/d | tools {r.get('tool_calls') or 0:6d} turns {r.get('turns') or 0:5d} | free {r['accepted']:3d}/{r['units']:<3d} | wt {r['worktrees']:2d} | {r['top'][:2]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
