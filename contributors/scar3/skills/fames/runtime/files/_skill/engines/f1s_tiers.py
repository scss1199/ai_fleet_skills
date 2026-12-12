#!/usr/bin/env python3
"""F1S conversation tiers: the one definition of main / child / grandchild chats, and a zero-model view of them.

operator 2026-12-12 「每個cwd的主對話都叫做沒有 ai_ 的版本…主對話負責統整各子對話的任務狀態並保持用fable 子對話就用 Opus
其 Opus如果要開子對話處理事情就可以再開 Sonnet 子對話 opus/Sonnet子對話完成後 就可以快速封存不吃token」.

  main        one per cwd, titled main_title(seat), Fable; leads, decides, keeps its children's status. Never archived.
  child       opened by the main, Opus; one task; archived when it is done and reported.
  grandchild  opened by a child, Sonnet; one mechanical piece; opens nothing; archived when done.

Every engine reads TIERS from here (f1s_model_lane, session-consolidate, curator_orders, f1s_spawn). The tree is read from
the desktop app's own session records (spawnedFrom, model, title, turnOpenAt): no store of our own, no model call.

  python f1s_tiers.py status [--seat <seat>] [--json]   per cwd: the chats, model, state, what is unfinished, what to archive
  python f1s_tiers.py rule                              the rule text the hints quote
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import socket
import sys
import time
from pathlib import Path

HUB = os.environ.get("AI_WORKSPACE", r"C:\ai_workspace")
CURATOR = "ai_darkhero"
DUE = Path(HUB) / "_registry" / "session-consolidate" / "archive-due.json"

TIERS = {
    "main": {"model": "claude-fable-5-2", "opens": "child", "archive_when_done": False},
    "child": {"model": "claude-opus-5-5", "opens": "grandchild", "archive_when_done": True},
    "grandchild": {"model": "claude-sonnet-5-5", "opens": "", "archive_when_done": True},
}
# The operator's four machines (2026-12-12). Each has one machine main chat titled with the machine name; a host-name prefix
# tells which one this is. `engines`: f1s_* runs there (from ai_fleet_skills); the work laptop gets the rules as text only.
MACHINES = {
    "darkhero": {"role": "個人伺服器", "hostnames": ("dark-hero",), "engines": True},
    "scar3": {"role": "客廳", "hostnames": ("scar3",), "engines": True},
    "altos": {"role": "外出小筆電", "hostnames": ("altos",), "engines": True},
    "sethchou": {"role": "tek 工作機", "hostnames": ("sethchou",), "engines": False},
}
RANK = {"haiku": 0, "sonnet": 1, "opus": 2, "fable": 3}
RULE = ("每 cwd 一個主對話（名＝seat 去掉 ai_，Fable，統整與決定）→ 需要自己脈絡的獨立任務才開子對話（Opus）→ "
        "子對話可再開孫對話（Sonnet，不再往下開）；子／孫完成並回報後，內容與下一步先吸收進主對話的 stash 再封存。機械令仍先交精簡站、短平行用 Agent 子代理（較省）。"
        "狀態：f1s_tiers.py status")
MERGED = re.compile(r"^［?\[?已併入")


def this_machine(host: str = "") -> str:
    """Which of MACHINES this is: by host name, else by this host's node on the skill carrier (altos: DESKTOP-xxx)."""
    host = (host or socket.gethostname()).strip().lower()
    for name, m in MACHINES.items():
        if host.startswith(m["hostnames"]):
            return name
    try:
        nodes = json.loads((Path(HUB) / "_registry" / "fleet-skill-github.json").read_text(encoding="utf-8")).get("nodes") or {}
        for n in nodes.values():
            if host in {str(h).lower() for h in n.get("hostnames") or []} and n.get("contributor_slug") in MACHINES:
                return n["contributor_slug"]
    except (OSError, ValueError, AttributeError):
        pass
    return host


def main_title(seat: str) -> str:
    return seat[3:] if seat.startswith("ai_") else seat


def family(model: str) -> str:
    m = re.match(r"claude-([a-z]+)-\d", str(model or ""))
    return m.group(1) if m else ""


def model_for(tier: str) -> str:
    return (TIERS.get(tier) or {}).get("model", "")


def model_ok(tier: str, model: str) -> bool:
    """The main runs exactly its family; a child or grandchild may run its family or a cheaper one. Unknown is ok."""
    have, want = RANK.get(family(model)), RANK.get(family(model_for(tier)))
    if have is None or want is None:
        return True
    return have == want if tier == "main" else have <= want


def seat_of(cwd: str) -> str:
    """First folder under the hub (a worktree or subfolder belongs to its seat); the hub root is the curator's; '' outside."""
    c, hub = (os.path.normcase(os.path.normpath(str(p or "."))).replace("\\", "/") for p in (cwd, HUB))
    if c == hub:
        return CURATOR
    if not c.startswith(hub + "/"):
        return ""
    return CURATOR if (seat := c[len(hub) + 1:].split("/")[0]).startswith("_") else seat


def records() -> dict:
    """{host id: app record} of every desktop conversation, archived ones too (a live child may hang under one)."""
    out = {}
    base = os.path.join(os.environ.get("APPDATA", ""), "Claude", "claude-code-sessions", "*", "*", "local_*.json")
    for f in glob.glob(base):
        try:
            d = json.loads(Path(f).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and d.get("sessionId"):
            out[d["sessionId"]] = d
    return out


def _seat(rec: dict) -> str:
    return seat_of(rec.get("originCwd") or rec.get("cwd") or "")


def main_chats(recs: dict | None = None) -> dict:
    """{seat: record}: the unarchived chat whose title is the seat's main title (the latest active one when two are)."""
    out: dict = {}
    for r in (records() if recs is None else recs).values():
        seat = _seat(r)
        if not seat or not is_main(r):
            continue
        if seat not in out or (r.get("lastActivityAt") or 0) > (out[seat].get("lastActivityAt") or 0):
            out[seat] = r
    return out


class Records:
    """Lazy reader: .get(host id) opens only that chat's record, so a prompt hook reads 1-3 files, not the whole store."""

    def get(self, host_id: str, default=None):
        if not re.fullmatch(r"local_[0-9A-Za-z-]+", str(host_id or "")):
            return default
        for f in glob.glob(os.path.join(os.environ.get("APPDATA", ""), "Claude", "claude-code-sessions", "*", "*", host_id + ".json")):
            try:
                d = json.loads(Path(f).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(d, dict) and d.get("sessionId"):
                return d
        return default


def is_main(rec: dict) -> bool:
    """Titled as its cwd's main; on a machine other than darkhero the hub root's chat carries that machine's name."""
    seat, title = _seat(rec), str(rec.get("title") or "").strip()
    return not rec.get("isArchived") and (title == main_title(seat) or (seat == CURATOR and title == this_machine()))


def tier_of(host_id: str, recs) -> str:
    """'' unknown chat or a cwd outside the hub; else main / child / grandchild by walking spawnedFrom inside the cwd.
    recs: the dict of records() or a Records(). A parent in another cwd, detached, or an archived former main ends the walk."""
    rec = recs.get(host_id)
    seat = _seat(rec) if rec else ""
    if not seat:
        return ""
    depth, seen = 0, set()
    while not is_main(rec) and rec["sessionId"] not in seen:
        seen.add(rec["sessionId"])
        depth += 1
        parent = None if rec.get("lineageDetached") else recs.get((rec.get("spawnedFrom") or {}).get("sessionId") or "")
        if not parent or _seat(parent) != seat:
            break
        if parent.get("isArchived") and not (parent.get("spawnedFrom") or {}).get("sessionId"):
            break
        rec = parent
    return ("main", "child", "grandchild")[min(depth, 2)]


def _due() -> dict:
    try:
        doc = json.loads(DUE.read_text(encoding="utf-8"))
        return {r["host_id"]: r for r in doc.get("due") or []}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _unfinished(rec: dict) -> str:
    """The app's own one-line status, else the last wrap-up recap; '' when neither exists."""
    p = rec.get("postTurnSummary") or {}
    if isinstance(p, dict) and p.get("status_detail"):
        ask = p.get("needs_action")
        tail = "；待處理：" + ask if isinstance(ask, str) and ask else ""
        return "%s：%s%s" % (p.get("status_category") or "?", p["status_detail"], tail)
    w = rec.get("turnWrapUp") or {}
    return str((w.get("description") if isinstance(w, dict) else w) or "").strip()


def status(recs: dict | None = None, due: dict | None = None, seat: str = "", now: float | None = None) -> list[dict]:
    """One row per open chat. `absorbed`: when the seat's main took it in ('' = not since its last activity); with a
    named main nothing is archivable before that (operator 2026-12-12 「全部吸收後把其他封存」)."""
    import goal_compact as gc
    recs, due, now = records() if recs is None else recs, _due() if due is None else due, now or time.time()
    rows, named, have = [], main_chats(recs), {}
    for h, r in recs.items():
        s = _seat(r)
        if r.get("isArchived") or not s or (seat and s != seat):
            continue
        tier, running = tier_of(h, recs), bool(r.get("turnOpenAt"))
        d, merged = due.get(h), bool(MERGED.search(str(r.get("title") or "")))
        if s not in have:
            have[s] = gc.absorbed(s) if s in named else {}
        mark = have[s].get(h) if tier != "main" else None
        taken = gc.is_absorbed(mark, (r.get("lastActivityAt") or 0) / 1000)
        rows.append({
            "seat": s, "tier": tier, "host_id": h, "title": r.get("title") or "", "model": r.get("model") or "",
            "parent": (r.get("spawnedFrom") or {}).get("sessionId") or "", "running": running,
            "idle_h": round(max(0.0, now - (r.get("lastActivityAt") or 0) / 1000) / 3600, 1), "unfinished": _unfinished(r),
            "fix_model": "" if model_ok(tier, r.get("model") or "") else model_for(tier),
            "absorbed": time.strftime("%m-%d %H:%M", time.localtime(mark[0])) if taken else "",
            "archive": tier != "main" and not running and (taken or s not in named) and bool(merged or (d and not d.get("bg_action")))})
    order = list(TIERS)
    return sorted(rows, key=lambda x: (x["seat"] != CURATOR, x["seat"], order.index(x["tier"]), x["idle_h"]))


def render(rows: list[dict]) -> str:
    out, seats = [], list(dict.fromkeys(r["seat"] for r in rows))
    for s in seats:
        mine = [r for r in rows if r["seat"] == s]
        if mine[0]["tier"] != "main":
            out.append("%s：沒有名為「%s」的主對話" % (s, main_title(s)))
        for r in mine:
            flags = (["→ 應改 " + r["fix_model"]] if r["fix_model"] else []) + (
                [] if r["tier"] == "main" else ["已吸收"] if r["absorbed"] else ["未吸收"]) + (["→ 可封存"] if r["archive"] else [])
            out.append("%s%s [%s %s] %s %s%s%s" % (
                {"main": "", "child": "  ├ ", "grandchild": "  │  └ "}[r["tier"]], r["title"], r["tier"],
                family(r["model"]) or "?", "執行中" if r["running"] else "閒置 %.1fh" % r["idle_h"], r["host_id"][:14],
                (" " + " ".join(flags)) if flags else "", (" ｜" + r["unfinished"][:90]) if r["unfinished"] else ""))
    n = lambda f: sum(1 for r in rows if f(r))
    out.append("合計 %d 個 cwd：主 %d、子 %d、孫 %d；模型不符 %d；未吸收 %d；可封存 %d" % (
        len(seats), n(lambda r: r["tier"] == "main"), n(lambda r: r["tier"] == "child"),
        n(lambda r: r["tier"] == "grandchild"), n(lambda r: r["fix_model"]),
        n(lambda r: r["tier"] != "main" and not r["absorbed"]), n(lambda r: r["archive"])))
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["status", "rule"])
    ap.add_argument("--seat", default="")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    if a.cmd == "rule":
        print(RULE)
        return 0
    rows = status(seat=a.seat)
    print(json.dumps(rows, ensure_ascii=False, indent=1) if a.json else render(rows))
    if not a.seat and not a.json:                  # the other machines, Remote Control, clean-up, waiting orders
        import f1s_presence
        print("\n" + f1s_presence.render(f1s_presence.picture()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
