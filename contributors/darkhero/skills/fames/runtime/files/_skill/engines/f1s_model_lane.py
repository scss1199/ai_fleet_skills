#!/usr/bin/env python3
"""f1s_model_lane.py -- Fable/Opus hybrid: a conversation never stalls because one model's quota is spent.

operator 2026-11-17: 「建立一個fable/opus的混合對話系統以免在對話推進的時候因為某一個模型額度到了就卡住 尤其是授權可以使用fable的
對話都要把這個學會並融入f1s」. Measured the same day: Weekly · Fable 99% while Weekly · all models 64%.

How it works (zero model cost; the hook only prints a line, the conversation makes the calls):
  * `record` stores the plan windows from the app's get_usage tool (`mcp__ccd_session_mgmt__get_usage`) in
    _registry/model-lanes.json. Only the app knows the percentages; transcripts do not carry them.
  * `target(model)` says which model a conversation on `model` should move to: a family whose own window is at or over
    THRESHOLD_PCT (or whose transcript tail shows "Usage limit reached") falls back to its partner family, unless the
    all-models window is full too (then nothing helps and nothing is said). A window past its reset time counts as empty;
    state older than STALE_S says nothing (unknown is not full).
  * A conversation cannot change its own model (set_session_model refuses "self"), so `line()` tells it to start a
    tiny helper session (Haiku, two tool calls) that switches it from its next turn on; the turn in flight finishes on
    the grace allowance. `note_switch` records the move so the same conversation goes back once that window
    has reset -- except to Fable, which is no longer anyone's default (operator 2026-12-18).
CLI: record --json FILE|- | status | target MODEL | note-switch SESSION FROM TO
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import subprocess as _sp


def _tiers(*args: str) -> str:
    """Chat-tier lookups from hub.exe (Rust tiers; f1s_tiers.py is being retired)."""
    return _sp.run([os.path.join(os.environ.get("AI_WORKSPACE", r"C:\ai_workspace"), "_skill", "engines", "rust", "target", "deploy", "hub.exe"), "tiers", *args], capture_output=True, text=True, timeout=60,
                   creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0)).stdout.strip()

HUB = os.environ.get("AI_WORKSPACE", r"C:\ai_workspace")
STATE = Path(HUB) / "_registry" / "model-lanes.json"
THRESHOLD_PCT = 95
STALE_S = 6 * 3600
PARTNER = {"fable": "claude-opus-5-5", "opus": "claude-fable-5-2"}
HELPER_MODEL = "claude-haiku-5-5"
LIMIT_HIT = "Usage limit reached"
MAIN_MODEL = _tiers("model-for", "main")     # every cwd's main chat (operator 2026-12-12; ai_darkhero only since 11-28)
FAMILY = re.compile(r"claude-([a-z]+)-\d")


def family(model: str) -> str:
    m = FAMILY.match(str(model or ""))
    return m.group(1) if m else ""


def _utc(s: str) -> float:
    """ISO 'Z' time -> epoch (the app reports reset times in UTC)."""
    import calendar
    try:
        return float(calendar.timegm(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return 0.0


def _load(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def _save(doc: dict, path: Path) -> None:
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def record(usage: dict, path: Path = STATE, now: float | None = None) -> dict:
    """Keep the plan windows from get_usage: {'all': {...}, 'fable': {...}, 'opus': {...}}; switches are kept."""
    now = time.time() if now is None else now
    doc = _load(path)
    windows = {}
    for w in ((usage or {}).get("plan") or {}).get("windows") or []:
        label = str(w.get("label") or "").lower()
        key = "all" if "all models" in label else next((f for f in PARTNER if f in label), "")
        if key:
            windows[key] = {"pct": float(w.get("percentUsed") or 0), "resets": _utc(w.get("resetsAt") or "")}
    doc.update(schema=1, at=now, windows=windows)
    doc.setdefault("switched", {})
    _save(doc, path)
    return doc


def _pct(doc: dict, key: str, now: float) -> float | None:
    w = (doc.get("windows") or {}).get(key)
    if not w:
        return None
    return 0.0 if w.get("resets") and now >= float(w["resets"]) else float(w.get("pct") or 0)


WEEK_S = 7 * 86400
PACE_MARGIN_PCT = 10.0


def pace(path: Path = STATE, now: float | None = None, margin: float = PACE_MARGIN_PCT) -> tuple[bool, str]:
    """(ahead, why): the weekly all-models window is used faster than linear by more than `margin` points.
    Measured 2026-12-04: the plan hit its weekly limit while rlz_chain kept issuing rounds (264 orders in 7 days,
    132.6M of 298M Opus-relative wake tokens); nothing tied machine-issued work to the quota. Unknown or a reading
    older than STALE_S is not ahead (fail-open): the next get_usage record decides."""
    now = time.time() if now is None else now
    doc = _load(path)
    w = (doc.get("windows") or {}).get("all") or {}
    try:
        at, resets, pct = float(doc.get("at") or 0), float(w.get("resets") or 0), float(w.get("pct") or 0)
    except (TypeError, ValueError):
        return False, "plan pace unknown"
    if not resets or now - at > STALE_S or now >= resets:
        return False, "plan pace unknown"
    linear = max(0.0, min(1.0, 1 - (resets - now) / WEEK_S)) * 100
    if pct >= THRESHOLD_PCT or pct > linear + margin:
        return True, f"plan week {pct:.0f}% used vs {linear:.0f}% linear"
    return False, f"plan week {pct:.0f}% used vs {linear:.0f}% linear"


def _limit_hit(transcript: Path | None, tail: int = 256 * 1024) -> bool:
    """The last user-side message carries the app's limit notice (after the last assistant reply of a new model, no)."""
    if not transcript:
        return False
    try:
        size = transcript.stat().st_size
        with open(transcript, "rb") as fh:
            fh.seek(max(0, size - tail))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    for raw in text.splitlines():                      # only the app's own notice: a user record with string content
        if LIMIT_HIT not in raw:
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        content = (o.get("message") or {}).get("content") if o.get("type") == "user" else None
        if isinstance(content, str) and content.lstrip().startswith("[" + LIMIT_HIT):
            return True
    return False


def target(model: str, path: Path = STATE, transcript: Path | None = None, now: float | None = None):
    """(model to move to, why) or (None, '')."""
    now = time.time() if now is None else now
    fam = family(model)
    if fam not in PARTNER:
        return None, ""
    doc = _load(path)
    fresh = bool(doc) and now - float(doc.get("at") or 0) <= STALE_S
    if fresh:
        partner = _pct(doc, family(PARTNER[fam]), now)
        if partner is not None and partner >= THRESHOLD_PCT:
            return None, ""                            # never move onto a spent partner (ping-pong)
        everything = _pct(doc, "all", now)
        if everything is not None and everything >= THRESHOLD_PCT:
            return None, ""
        own = _pct(doc, fam, now)
        if own is not None and own >= THRESHOLD_PCT:
            return PARTNER[fam], f"{fam.capitalize()} weekly {own:.0f}%"
    if _limit_hit(transcript):
        return PARTNER[fam], f"{fam.capitalize()} limit reached in this conversation"
    return None, ""


def note_switch(session_id: str, from_model: str, to_model: str, path: Path = STATE, now: float | None = None) -> None:
    doc = _load(path) or {"schema": 1}
    doc.setdefault("switched", {})[session_id] = {"from": from_model, "to": to_model,
                                                  "at": time.time() if now is None else now}
    _save(doc, path)


def _helper(session_id: str, model: str) -> str:
    return ("call mcp__ccd_session_mgmt__set_session_model (load with ToolSearch) with session_id \"self\" and model "
            f"{model}; only if the app refuses, start a helper session (mcp__ccd_session__start_session: initiation \"user_asked\", context \"fresh\", "
            f"same cwd, use_worktree false, model \"{HELPER_MODEL}\", effort \"low\") whose whole prompt is: "
            f"\"Load mcp__ccd_session_mgmt__set_session_model with ToolSearch, then call it with session_id {session_id} and model "
            f"{model}; reply with one line: the model now set or the refusal text. No other tool calls.\" "
            f"Then run `python C:/ai_workspace/_skill/engines/f1s_model_lane.py note-switch {session_id} <current model> {model}` "
            "and keep working: the switch takes effect from the next turn. No question to the operator.")


CHILD_NAME = re.compile(r"[｜|]\s*[陰陽]|opus|sonnet|haiku", re.I)


def is_child_name(name: str) -> bool:
    """A yin/yang child chat (title "<seat>｜陰：…" / "｜陽：…") or a chat the operator titled with another model is not
    the main chat; an unknown title is treated as a child (say nothing rather than nag the wrong chat)."""
    return not name or bool(CHILD_NAME.search(name))


def main_line(session_id: str, model: str, seat: str, path: Path = STATE, now: float | None = None) -> str:
    """operator 2026-12-18 「主對話改成 Opus 5.5 medium，不用 Fable 當預設」: a main chat on another model is told to
    move to the main model (hub.exe tiers) while that window has room. Only desktop conversations (local_ ids): each cwd has one
    main chat and headless stations have no host id. Unknown or old windows say nothing."""
    now = time.time() if now is None else now
    doc = _load(path)
    if not seat or not str(session_id).startswith("local_") or family(model) in ("", family(MAIN_MODEL)):
        return ""
    if not doc or now - float(doc.get("at") or 0) > STALE_S:
        return ""
    for key in (family(MAIN_MODEL), "all"):
        pct = _pct(doc, key, now)
        if (pct is None and key == "all") or (pct or 0) >= THRESHOLD_PCT:
            return ""
    return (f"MODEL LANE — main chat of {seat} runs {model}; its default is {MAIN_MODEL} at medium effort: "
            + _helper(session_id, MAIN_MODEL))


def tier_line(session_id: str, model: str, tier: str, path: Path = STATE, now: float | None = None) -> str:
    """operator 2026-12-12: a child chat runs Opus, a grandchild Sonnet (f1s_tiers.TIERS). A chat above its tier is moved
    down; a cheaper one stays. Silent when the tier's own model is spent (the quota lane put it where it is)."""
    if tier not in ("child", "grandchild") or not str(session_id).startswith("local_") or _tiers("model-ok", tier, str(model or "")) == "True":
        return ""
    want = _tiers("model-for", tier)
    if target(want, path, None, now)[0]:
        return ""
    return f"MODEL LANE — this is a {tier} chat running {model}; its tier runs {want} (f1s_tiers.py): " + _helper(session_id, want)


def line(session_id: str, model: str, path: Path = STATE, transcript: Path | None = None, now: float | None = None,
         *, seat: str = "", tier: str = "") -> str:
    """The hook line for this conversation: switch away from a spent model, back once it has reset (never back
    up to Fable, operator 2026-12-18), or a main chat onto the main model."""
    now = time.time() if now is None else now
    if not session_id or not family(model):
        return ""
    to, why = target(model, path, transcript, now)
    if to:
        return f"MODEL LANE — {why} ≥ {THRESHOLD_PCT}%: this conversation ({session_id}) runs {model}; " + _helper(session_id, to)
    if tier in ("child", "grandchild"):              # never moved back up to Fable
        return tier_line(session_id, model, tier, path, now)
    sw = (_load(path).get("switched") or {}).get(session_id)
    if sw and family(sw.get("from")) != "fable" and family(sw.get("from")) != family(model) and model == sw.get("to"):
        back, _ = target(sw["from"], path, None, now)
        doc = _load(path)
        fresh = bool(doc) and now - float(doc.get("at") or 0) <= STALE_S
        own = _pct(doc, family(sw["from"]), now) if fresh else None
        if back is None and own is not None and own < THRESHOLD_PCT:
            return (f"MODEL LANE — {family(sw['from']).capitalize()} window is back ({own:.0f}%): move this conversation "
                    f"back to {sw['from']}; " + _helper(session_id, sw["from"]))
    return main_line(session_id, model, seat, path, now) if seat else ""


def stale_prompt(path: Path = STATE, now: float | None = None) -> str:
    """For the curator conversation only: refresh the windows when nobody recorded them for STALE_S/2."""
    now = time.time() if now is None else now
    doc = _load(path)
    if doc and now - float(doc.get("at") or 0) <= STALE_S / 2:
        return ""
    return ("MODEL LANE — plan windows unknown or old: call mcp__ccd_session_mgmt__get_usage and pipe its JSON into "
            "`python C:/ai_workspace/_skill/engines/f1s_model_lane.py record --json -`.")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--json", required=True, help="get_usage JSON file, or - for stdin")
    sub.add_parser("status")
    t = sub.add_parser("target")
    t.add_argument("model")
    n = sub.add_parser("note-switch")
    n.add_argument("session")
    n.add_argument("from_model")
    n.add_argument("to_model")
    a = ap.parse_args(argv)
    if a.cmd == "record":
        raw = sys.stdin.read() if a.json == "-" else Path(a.json).read_text(encoding="utf-8-sig")
        doc = record(json.loads(raw))
        print(json.dumps(doc.get("windows"), ensure_ascii=False))
    elif a.cmd == "status":
        print(json.dumps(_load(STATE), ensure_ascii=False, indent=1))
    elif a.cmd == "target":
        print(json.dumps(dict(zip(("to", "why"), target(a.model))), ensure_ascii=False))
    else:
        note_switch(a.session, a.from_model, a.to_model)
        print(f"noted {a.session}: {a.from_model} -> {a.to_model}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
