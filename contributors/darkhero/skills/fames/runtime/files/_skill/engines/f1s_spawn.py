#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# token-class: ZT
"""f1s_spawn.py -- child sessions start directly; a turn that cannot start them queues them, never a card.

operator 2026-11-27: 「不要等"在此開始" 就直接開始 ... 修正f1s所有的"在此開始"就是直接產生子對話開始 把這個流程都rust-lean化」.
The desktop app refuses start_session on turns nobody typed (hooks, send_message, Remote Control), and seats then fell
back to offer/own_initiative cards that wait for a click. The rule (Rust `f1s spawn decide`, Lean `_lean/f1s/SpawnRs.lean`):
  live child of that seat+role -> REUSE (send_message it) | same seat+role already queued -> DROP |
  turn may start sessions -> START (start_session user_asked) | otherwise -> QUEUE.  There is no CARD outcome.

  request <seat> --role main --title T --prompt-file F [--model M]   QUEUE a cwd's one main chat; any other role -> INLINE
  show <id>          the queued brief, to paste as start_session's prompt
  done <id> --session <local_id> | drop <id>
  line <seat>        the SPAWN QUEUE line (Rust `f1s spawn line`; the curator seat sees every seat)
  decide C L D       the rule alone (0/1 each)

Store: _registry/f1s-spawn-queue.jsonl (append-only, last row per id wins; reader: line/show, the prompt hook via
curator_orders.injection). Rows older than TTL_DAYS drop out of `line`.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import subprocess


def _model_for(tier: str) -> str:
    """The model of a chat tier, from hub.exe (Rust tiers; f1s_tiers.py is being retired)."""
    hub = os.path.join(os.environ.get("AI_WORKSPACE", r"C:\ai_workspace"), "_skill", "engines", "rust", "target", "deploy", "hub.exe")
    return subprocess.run([hub, "tiers", "model-for", tier], capture_output=True, text=True, timeout=60,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()

HERE = Path(__file__).resolve().parent
HUB = Path(os.environ.get("AI_WORKSPACE") or HERE.parent.parent)
QUEUE = HUB / "_registry" / "f1s-spawn-queue.jsonl"
EXE = HERE / "rust" / "target" / "deploy" / "f1s.exe"
CURATOR = "ai_darkhero"
TTL_DAYS = 7
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def decide(can_start: bool, live: bool, dup: bool) -> str:
    """Python reference of the Lean model; never returns a card."""
    if live:
        return "REUSE"
    if dup:
        return "DROP"
    return "START" if can_start else "QUEUE"


def rows(path: Path | None = None) -> dict[str, dict]:
    out: dict[str, dict] = {}
    try:
        text = (path or QUEUE).read_text(encoding="utf-8")
    except OSError:
        return out
    for raw in text.splitlines():
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("id"):
            out[r["id"]] = {**out.get(r["id"], {}), **r}
    return out


def _append(row: dict, path: Path | None = None) -> None:
    p = path or QUEUE
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def pending(seat: str, path: Path | None = None, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    return [r for r in rows(path).values() if r.get("state") == "pending"
            and (seat == CURATOR or r.get("seat") == seat) and now - float(r.get("t") or 0) < TTL_DAYS * 86400]


MAIN_ROLES = {"main", "l2"}
INLINE_WHY = ("This queue only opens a cwd's one main chat. Short work: an Agent subagent in the requesting chat. An independent task "
              "that needs its own context: the requesting chat itself calls start_session one tier down (operator 2026-12-12, "
              "f1s_tiers.py: main -> %s, child -> %s, a grandchild opens nothing), archived once it has reported."
              % (_model_for("child"), _model_for("grandchild")))


def request(seat: str, role: str, title: str, prompt: str, model: str = "", live: bool = False,
            path: Path | None = None, now: float | None = None) -> dict:
    if role.strip().lower() not in MAIN_ROLES:
        return {"decision": "INLINE", "why": INLINE_WHY}
    dup = any(r.get("seat") == seat and r.get("role") == role for r in pending(seat, path, now))
    act = decide(False, live, dup)
    out = {"decision": act}
    if act == "QUEUE":
        row = {"id": uuid.uuid4().hex[:10], "seat": seat, "role": role, "title": title, "model": model,
               "cwd": str(HUB / seat), "prompt": prompt, "t": int(time.time() if now is None else now), "state": "pending"}
        _append(row, path)
        out["id"] = row["id"]
    return out


def mark(rid: str, state: str, session: str = "", path: Path | None = None) -> bool:
    if rid not in rows(path):
        return False
    _append({"id": rid, "state": state, "session": session, "t_done": int(time.time())}, path)
    return True


def _line_py(seat: str, path: Path | None = None) -> str:
    ps = pending(seat, path)
    if not ps:
        return ""
    items = "; ".join(f"{r['seat']}/{r.get('role', '')} \"{r.get('title', '')}\" ({r['id']})" for r in ps[:6])
    return (f"SPAWN QUEUE — {len(ps)} child session(s) wait to start: {items}. On an operator-typed turn start each now "
            "(start_session user_asked, fresh, its cwd; brief = `python C:/ai_workspace/_skill/engines/f1s_spawn.py show <id>`), "
            "detach it if it is another seat's, then `f1s_spawn.py done <id> --session <local_id>`. Refused (automated turn): "
            "leave it queued. Never an offer/own_initiative card.")


def line(seat: str) -> str:
    """Rust first (same text, Lean-checked rule); the Python path when the exe is missing or fails. TTL is Python-only,
    so the Rust line is used only when no pending row is past its TTL."""
    if os.environ.get("F1S_SPAWN_PY") != "1" and EXE.is_file() and len(pending(seat)) == sum(
            1 for r in rows().values() if r.get("state") == "pending" and (seat == CURATOR or r.get("seat") == seat)):
        try:
            p = subprocess.run([str(EXE), "spawn", "line", seat], capture_output=True, timeout=5, creationflags=NOWIN)
            if p.returncode == 0:
                return p.stdout.decode("utf-8").rstrip("\n")
        except Exception:  # noqa: BLE001 - fail open to the reference
            pass
    return _line_py(seat)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("request")
    r.add_argument("seat")
    r.add_argument("--role", required=True)
    r.add_argument("--title", required=True)
    r.add_argument("--prompt-file", required=True)
    r.add_argument("--model", default="")
    r.add_argument("--live", action="store_true", help="a child of that role is already running")
    for name in ("show", "drop"):
        sub.add_parser(name).add_argument("id")
    d = sub.add_parser("done")
    d.add_argument("id")
    d.add_argument("--session", required=True)
    sub.add_parser("line").add_argument("seat")
    dc = sub.add_parser("decide")
    for k in ("can_start", "live", "dup"):
        dc.add_argument(k, choices=["0", "1"])
    a = ap.parse_args(argv)
    if a.cmd == "request":
        text = Path(a.prompt_file).read_text(encoding="utf-8")
        print(json.dumps(request(a.seat, a.role, a.title, text, a.model, a.live), ensure_ascii=False))
    elif a.cmd == "show":
        row = rows().get(a.id)
        if not row:
            print("unknown id", file=sys.stderr)
            return 1
        print(json.dumps({k: row.get(k) for k in ("seat", "role", "title", "cwd", "model")}, ensure_ascii=False))
        print(row.get("prompt", ""))
    elif a.cmd in ("done", "drop"):
        ok = mark(a.id, "started" if a.cmd == "done" else "dropped", getattr(a, "session", ""))
        print("ok" if ok else "unknown id")
        return 0 if ok else 1
    elif a.cmd == "line":
        out = line(a.seat)
        if out:
            print(out)
    else:
        print(decide(a.can_start == "1", a.live == "1", a.dup == "1"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
