#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# token-class: ZT
"""f1s_live.py — an idle conversation takes an F1S upgrade or a curator order the moment it lands.

operator 2026-10-24: 「目的就是當任何對話一閒置後立刻套用」. An open conversation already gets every upgrade at its
next prompt (UserPromptSubmit) and at its next tool call (PostToolUse mid-turn update); what it could not do is take
one while idle. Claude Code runs `wait` as an asyncRewake Stop hook: it starts when a turn ends and keeps running in
the background while the conversation sits idle. When the F1S contract files or this seat's curator orders change
(claude_session_hook._midturn_sig, the signature the mid-turn update uses) it lets the release finish writing
(SETTLE_S), prints the update text (claude_session_hook.live_update, recorded as delivered) to stderr and exits 2:
Claude Code wakes the model with that text. An upgrade that landed during the turn after its last tool call wakes the
conversation as soon as the turn ends.

It exits 0 without waking when the conversation turns active again (a user or assistant row lands in its transcript;
that turn's own hooks deliver), when a newer waiter for the same conversation takes over, when the kill switch is off,
after MAX_WAKES_PER_DAY wakes, when the Claude process is gone, or after LIFETIME_S. Any error exits 0: a broken
waiter never loops the model.

Capture watch (operator 2026-10-24, after a Google Meet caption scraper in a background tab stalled at 12:03 and nobody
noticed until the meeting ended 55 min later): a conversation that leaves a capture running that cannot be redone
(meeting recording, caption scraping, a stream download) registers it, and the same idle waiter watches it: a file that
stops growing for --stale-s wakes the conversation at once (CAPTURE STALLED), and --check-every-s wakes it on a beat to
re-verify what no file shows (CAPTURE CHECK). Captures are exempt from the daily wake cap until their --hours end.
claude-run-until-done-hook.py refuses to let a turn end on "it keeps recording until the end" without a registration.

  python f1s_live.py wait              # hook entry: the Stop payload on stdin
  python f1s_live.py start             # SessionStart asyncRewake entry: first turn of a rolled-over (cleared) chat
  python f1s_live.py status [--json]   # one row per conversation: seat, current or behind, waiter, wakes
  python f1s_live.py capture add --name meet-0824 --file <growing file> [--stale-s 90] [--check-every-s 300] [--hours 3]
  python f1s_live.py capture done --name meet-0824 | capture list   (session from CLAUDE_CODE_SESSION_ID or --session)
Kill switch: _registry/run-until-done.json  "live_wake": {"enabled": false}.
State: _registry/fames-hot/wait-<key>.json, capture-<key>.json (key = the conversation's mid-turn record key).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

HUB = Path(os.environ.get("AI_WORKSPACE") or Path(__file__).resolve().parents[2])
HOOK = HUB / "_skill" / "fleet-skills" / "token-preflight" / "scripts" / "claude_session_hook.py"
CONFIG = HUB / "_registry" / "run-until-done.json"
POLL_S = 5.0
GRACE_S = 10.0         # rows the host appends right after the Stop event (hook summaries) are not activity
SETTLE_S = 15.0        # a release rewrites several watched files; wake once, after the last one
SETTLE_MAX_S = 180.0
LIFETIME_S = 70 * 3600  # wired with timeout 259200 s (72 h); exit cleanly before the host kills the hook
MAX_WAKES_PER_DAY = 24
# A chat that answered a wake without one tool call is not the chat that does that work. Measured 2026-11-28 over 2
# days: 48 of 497 live wakes ran no tool and ended 「沒有下一步」 (1.9M Opus-relative, 81% of all no-op turns); 40 of
# them carried an open order into a chat that never takes orders (ai_metadata's monitor chat c2980808 six times, and
# it held the order claim, so the working chat was not woken). After one such wake the chat is not woken for orders,
# reviews or upgrades, and claims no order, until a later turn of its own runs a tool (at most NOOP_QUIET_S); after two
# inside a day, for the whole NOOP_QUIET_S. It holds only while another chat of the seat is idle and not quiet
# (other_waiter): a seat's only waiting chat is woken as before. Rollover, capture, hardware and thrash alerts
# still wake it.
NOOP_QUIET_S = 24 * 3600.0
# The prompt cache of an idle conversation lasts one hour. Measured 2026-11-13 over 7 days (446 live wakes, 81.4M
# Opus-relative): of 298 wakes that landed inside the hour 5 rewrote the cache, of 121 that landed later all 121 did,
# 180K each (the whole context at 1.25x), 21.8M in all. A self-review or prune order is not worth that: it reaches the
# conversation free at its next prompt, and f1s_fanout's sweep settles an unclaimed one mechanically.
COLD_AFTER_S = 55 * 60
DEFER_RE = re.compile(r"self-review|\bprune\b", re.I)
SHIP_STATE = HUB / "_registry" / "fames-hot" / "ship-state.json"  # written by ship-f1s.py around its steps
SHIP_MAX_S = 3600.0
# Hardware watch for the curator seat (operator standing mandate 2026-10-24: darkhero's hardware stability is the
# curator's job). The sensor log was empty 2026-10-21 04:03 .. 10-24 01:00 and nobody noticed: the 00:58 power loss
# has no record, and load_grant refuses every grant while the log is stale.
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
THRASH_TEXT = "Autocompact is thrashing"    # ai_metadata stopped on it 2026-11-02, 11-03 and 11-04 on a 136K trigger
THRASH_STATE = HUB / "_registry" / "fames-hot" / "thrash-watch.json"
THRASH_TAIL_BYTES = 65536
THRASH_WINDOW_S = 24 * 3600
THRASH_ALERT_EVERY_S = 6 * 3600
APP_SESSIONS = Path(os.environ.get("APPDATA") or Path.home()) / "Claude" / "claude-code-sessions"
ARTICLE_LOOP = HUB / "_registry" / "article-loop.json"
ARTICLE_STORE = HUB / "_registry" / "f1s-apply.json"
ARTICLE_LOOP_PIN_S = 24 * 3600     # the named conversation has this long; then any idle curator chat takes the batch
HW_RING = Path(r"D:\__hwlog")
HW_STATE = HUB / "_registry" / "fames-hot" / "hw-watch.json"
HW_STALE_S = 300.0
HW_ALERT_EVERY_S = 1800.0
# One curator conversation per review (2026-10-27: an answered ai_trader order woke three idle curator chats; one
# closed it at 11:14:44, another again at 11:15:33, the third reopened it at 11:15:52). When only the review queue
# changed, the first waiter to claim it wakes; the others record the change quietly while the claim is fresh.
REVIEW_CLAIM = HUB / "_registry" / "fames-hot" / "review-claim.json"
REVIEW_LEASE_S = 1800.0
REVIEW_CONFIRM_S = 1.0
ORDER_LEASE_S = 1800.0                                     # claim_orders: one idle chat per new order
ACTIVE_TYPES = ("user", "assistant")
# Real Claude / Codex conversations carry a UUID; the FAMES run-cases probes write ids like "claude-session".
SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
HEAD = ("F1S LIVE UPDATE — this conversation was idle when an F1S upgrade or a curator order landed (operator "
        "2026-10-24: apply it the moment a conversation is idle). Answer any open curator order now; otherwise take "
        "the new contract on board, do nothing else, and end the turn with 「沒有下一步」. The reply that was on screen "
        "stands: do not repeat it, write only what this update adds.")


def _now() -> float:
    return time.time()


def _iso(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(epoch if epoch is not None else _now(), timezone.utc).isoformat()


def load_hook():
    spec = importlib.util.spec_from_file_location("f1s_live_session_hook", HOOK)
    if spec is None or spec.loader is None:
        raise ImportError(str(HOOK))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.HUB = HUB
    return mod


def upgrade_wake() -> bool:
    """2026-11-01: a release that only changes the directive, the rules or live.md no longer wakes idle chats by default.
    Measured over 7 days: 154 such wakes, each re-reading a 200-440K context to answer 「沒有下一步」; the next prompt
    or tool call carries the new contract anyway. `live_wake.upgrade_wake: true` restores the old behaviour."""
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig")).get("live_wake") or {}
        return cfg.get("upgrade_wake", False) is True
    except (OSError, ValueError, AttributeError):
        return False


def noop_quiet() -> bool:
    """`live_wake.noop_quiet: false` turns the no-op quiet rule off (see NOOP_QUIET_S)."""
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig")).get("live_wake") or {}
        return cfg.get("noop_quiet", True) is not False
    except (OSError, ValueError, AttributeError):
        return True


def ran_tool(transcript: Path, offset: int) -> bool | None:
    """True when an assistant row after `offset` called a tool, False when it replied without one; None when there is
    no reply after `offset` or the transcript cannot be read."""
    try:
        with transcript.open("rb") as fh:
            fh.seek(max(0, int(offset)))
            data = fh.read()
    except (OSError, ValueError, TypeError):
        return None
    spoke = False
    for raw in data.split(b"\n"):
        if b'"assistant"' not in raw:
            continue
        try:
            row = json.loads(raw.decode("utf-8-sig"))
            blocks = row["message"]["content"] if row.get("type") == "assistant" else ()
        except (ValueError, UnicodeDecodeError, KeyError, TypeError, AttributeError):
            continue
        for block in blocks if isinstance(blocks, list) else ():
            kind = block.get("type") if isinstance(block, dict) else ""
            if kind == "tool_use":
                return True
            spoke = spoke or kind == "text"
    return False if spoke else None                        # no reply written since: nothing to judge


def other_waiter(seat: str, session_id: str, now: float | None = None) -> bool:
    """True when another conversation of `seat` is idle with a live waiter that is not itself quiet: someone else can
    take what this one is not woken for. A seat's only waiting chat is woken as before, so no order stalls."""
    now = now if now is not None else _now()
    try:
        paths = list((HUB / "_registry" / "fames-hot").glob("wait-*.json"))
    except OSError:
        return False
    for path in paths:
        w = _read(path)
        if (w.get("seat") == seat and w.get("session_id") not in (None, "", session_id) and w.get("state") == "waiting"
                and float(w.get("quiet_until") or 0) <= now and _alive(w.get("pid"))):
            return True
    return False


def enabled(seat: str = "") -> bool:
    """live_wake.enabled for all; a seat named in live_wake.seats_off is never woken: its orders wait for a typed prompt."""
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig")).get("live_wake") or {}
        return cfg.get("enabled", True) is not False and not (seat and seat in (cfg.get("seats_off") or []))
    except (OSError, ValueError, AttributeError):
        return True


def cold_after_s() -> float:
    """Idle seconds after which a deferrable order no longer wakes; `live_wake.cold_after_min: 0` wakes as before."""
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig")).get("live_wake") or {}
        return float(cfg.get("cold_after_min", COLD_AFTER_S / 60)) * 60
    except (OSError, ValueError, AttributeError, TypeError):
        return COLD_AFTER_S


def cold_deferrable(titles: dict | None, known, idle_s: float) -> bool:
    """True when every row that is new since the last delivery is a self-review or prune order and the conversation
    has been idle past the cache lifetime. Anything unknown (no titles, no prior rows, nothing new) wakes as before."""
    limit = cold_after_s()
    if not limit or idle_s <= limit or titles is None or known is None:
        return False
    new = set(titles) - set(known)
    return bool(new) and all(DEFER_RE.search(titles[k] or "") for k in new)


STATION_FAIL_MAX = 2    # same number as curator_orders.STATION_FAIL_MAX: after it the conversation is woken
STATION_OVER_K = 80     # a conversation holding more context than this is not woken for a routine order
TAIL_BYTES = 262144


def station_over_tokens() -> int:
    """`live_wake.station_over_k`: context size (K tokens) above which a routine order goes to a lean station instead of
    waking the conversation; 0 wakes as before.  Measured 2026-11-14 over two days: 52 of 52 live wakes landed in a
    conversation holding 99K-213K, 11.3M Opus-relative tokens, to do work a 50K station does."""
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig")).get("live_wake") or {}
        return int(float(cfg.get("station_over_k", STATION_OVER_K)) * 1000)
    except (OSError, ValueError, AttributeError, TypeError):
        return STATION_OVER_K * 1000


_CONTEXT_MEMO: dict = {}   # (path, settled) -> ((mtime_ns, size), tokens): an idle poll re-asked the same unchanged tail every 5 s


def _stat_key(path: Path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def context_tokens(transcript: Path, settled: bool = False) -> int:
    """What the next call of this conversation would re-read: the last main-chain model call's whole input. 0 = unknown.
    `settled`: 0 as well when a compaction came after that call (the size it shows is the one the compaction removed).
    Memoised on (mtime_ns, size): a transcript that did not change is not re-read (lean-cost 2026-11-20)."""
    key = _stat_key(transcript)
    memo = _CONTEXT_MEMO.get((str(transcript), settled))
    if key is not None and memo and memo[0] == key:
        return memo[1]
    tokens = _context_tokens_scan(transcript, settled)
    if key is not None:
        if len(_CONTEXT_MEMO) > 64:
            _CONTEXT_MEMO.clear()
        _CONTEXT_MEMO[(str(transcript), settled)] = (key, tokens)
    return tokens


def _context_tokens_scan(transcript: Path, settled: bool = False) -> int:
    try:
        with transcript.open("rb") as fh:
            fh.seek(max(0, _size(transcript) - TAIL_BYTES))
            data = fh.read()
    except OSError:
        return 0
    for raw in reversed(data.split(b"\n")):
        if settled and b'"compact_boundary"' in raw and b'"subtype"' in raw and b'"usage"' not in raw:
            return 0
        if b'"usage"' not in raw:
            continue
        try:
            row = json.loads(raw.decode("utf-8-sig"))
            usage = row["message"]["usage"]
        except (ValueError, UnicodeDecodeError, KeyError, TypeError):
            continue
        if row.get("type") != "assistant" or row.get("isSidechain") or not isinstance(usage, dict):
            continue
        return sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    return 0


def station_route(index: dict | None, known, context: int) -> tuple[list[int], int] | None:
    """(order numbers a lean station takes, orders held for the next prompt) at any conversation size (2026-12-04, was
    only over station_over_k) when every row new since the last delivery is one of the seat's own open orders that no conversation owns
    (operator 2026-12-04: an order is a file, a station tries it first, whatever kind it is).  Held, not sent: a
    self-review or ledger order (needs the conversation's own history), a reopened order, and an order a station already
    gave back STATION_FAIL_MAX times; the next prompt shows them, no wake.  None = wake as before:
    switched off, anything unknown, a review row, an order a conversation owns, or a freeze."""
    limit = station_over_tokens()
    # operator 2026-12-04 「把 80K 以下的對話也改成先走精簡站」: the conversation's size no longer matters, `context` stays in
    # the signature for callers; station_over_k 0 still switches the route off.
    if not limit or index is None or known is None:
        return None
    new = [index[k] for k in set(index) - set(known)]
    if not new or not all(o.get("open") and o.get("unowned") and not o.get("freeze") and isinstance(o.get("n"), int) for o in new):
        return None
    held = [o for o in new if o.get("ledger") or o.get("reopened") or o.get("capped")
            or "self-review" in (o.get("title") or "").lower()]
    return sorted(o["n"] for o in new if o not in held), len(held)


PRIORITY = HUB / "_registry" / "cwd-priority.json"   # operator 2026-11-23: per-cwd wake tiers


def seat_tier(seat: str) -> str:
    """The seat's tier from cwd-priority.json (T0 wakes at once). Fail-open: a missing or broken file, or a seat that
    is not listed, returns the file's default ("T2"), which keeps the holds exactly as before."""
    try:
        doc = json.loads(PRIORITY.read_text(encoding="utf-8-sig"))
        for tier, seats in (doc.get("tiers") or {}).items():
            if isinstance(seats, list) and seat in seats:
                return str(tier)
        return str(doc.get("default") or "T2")
    except (OSError, ValueError, AttributeError, TypeError):
        return "T2"


def holds_apply(seat: str) -> bool:
    """False for a T0 seat: the cold_deferrable hold does not apply, the conversation is woken. station_route is not
    tier-gated (2026-12-04): a station tries an order first for every seat."""
    return seat_tier(seat) != "T0"


def spawn_station(seat: str, cwd: str, n: int) -> None:
    """Hand one order to f1s_station in a detached, windowless process (pythonw + CREATE_NO_WINDOW)."""
    import subprocess
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe") if os.name == "nt" else sys.executable
    if not os.path.exists(exe):
        exe = sys.executable
    argv = [exe, str(HUB / "_skill" / "engines" / "f1s_station.py"), "order", "--seat", seat, "--cwd", cwd, "--n", str(n)]
    subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=0x08000000 | 0x00000008 if os.name == "nt" else 0, close_fds=True)


def wait_path(hook, surface_id: str, session_id: str) -> Path:
    return hook._midturn_path(surface_id, session_id).with_name(
        hook._midturn_path(surface_id, session_id).name.replace("midturn-", "wait-", 1))


def _apply_ledger(path: Path) -> dict:
    """f1s-apply.json is a base file plus a journal: f1s_apply.read_ledger sees both, a bare read misses the newest rows."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        import f1s_apply
        return f1s_apply.read_ledger(str(path))
    except ImportError:
        return _read(path)


def _read(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = path.with_name(path.name + f".{os.getpid()}.tmp")
    stage.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    os.replace(stage, path)


def turned_active(transcript: Path, offset: int) -> bool:
    """A user or assistant row written after `offset`: the conversation is in a turn again."""
    try:
        with transcript.open("rb") as fh:
            fh.seek(offset)
            data = fh.read()
    except OSError:
        return False
    for raw in data.split(b"\n"):
        try:
            row = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(row, dict) and row.get("type") in ACTIVE_TYPES:
            return True
    return False


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _claude_ancestor() -> int | None:
    try:
        import psutil
        proc = psutil.Process(os.getpid()).parent()
        while proc is not None:
            if proc.name().lower().startswith("claude"):
                return proc.pid
            proc = proc.parent()
    except Exception:
        pass
    return None


def _alive(pid: int | None) -> bool:
    if not pid:
        return True
    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:
        return True


DECISIONS = HUB / "_registry" / "fames-hot" / "wake-decisions.jsonl"


def _code_sig() -> tuple:
    try:
        st = os.stat(os.path.abspath(__file__))
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return ()


# 2026-11-28 01:52Z: six idle jci_taipei chats woke at once for one order (6 x ~150K cold) although claim_orders had
# shipped 8 h earlier: five waiters had started before it and decided with the code they were born with. A waiter whose
# own file changed hands its doc to the new file (main -> handoff) instead of deciding with old code.
CODE_SIG = _code_sig()
HANDOFF_ENV = "F1S_LIVE_HANDOFF"
HANDOFF_MAX = 8                                            # handoffs in one chain; past it the old code decides


def code_changed() -> bool:
    if int(os.environ.get(HANDOFF_ENV) or 0) >= HANDOFF_MAX:
        return False
    now = _code_sig()
    return bool(now) and bool(CODE_SIG) and now != CODE_SIG


def handoff(raw: bytes, run=None, write=None) -> int:
    """Rerun this `wait` doc on the current f1s_live.py (no window) and pass its exit code and wake text through."""
    import subprocess
    run = run or subprocess.run
    env = dict(os.environ, **{HANDOFF_ENV: str(int(os.environ.get(HANDOFF_ENV) or 0) + 1)})
    try:
        r = run([sys.executable, os.path.abspath(__file__), "wait"], input=raw, env=env, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        return 0
    if r.returncode == 2 and r.stderr:
        try:
            (write or _stderr_write)(r.stderr)
        except Exception:  # noqa: BLE001
            return 0
        return 2
    return 0


def _stderr_write(data: bytes) -> None:
    sys.stderr.buffer.write(data)
    sys.stderr.flush()
DECISIONS_MAX = 2000


def note_decision(seat: str, session_id: str, **fields) -> None:
    """One line per settled idle-wake decision (read by `f1s_live.py why <seat>`): on 2026-11-27 the ai_career waiter
    overwrote its only record and why it stayed quiet could not be proven. Kept to the last DECISIONS_MAX lines."""
    try:
        line = json.dumps({"at": _iso(), "seat": seat, "session": session_id[:8], **fields}, ensure_ascii=False)
        rows = DECISIONS.read_text(encoding="utf-8").splitlines() if DECISIONS.is_file() else []
        rows = (rows + [line])[-DECISIONS_MAX:]
        DECISIONS.write_text("\n".join(rows) + "\n", encoding="utf-8")
    except OSError:
        pass


def why(seat: str, limit: int = 20) -> list[dict]:
    try:
        rows = [json.loads(x) for x in DECISIONS.read_text(encoding="utf-8").splitlines() if x.strip()]
    except (OSError, ValueError):
        return []
    return [r for r in rows if r.get("seat") == seat][-limit:]


def shipping(now: float | None = None) -> bool:
    """A ship-f1s run is between its first and last step (pid alive, under SHIP_MAX_S): its bump, bundle and
    install rewrite the watched files minutes apart (1.45.81, 2026-10-24), so waking now would wake again later."""
    doc = _read(SHIP_STATE)
    if doc.get("state") != "running":
        return False
    try:
        age = (now if now is not None else _now()) - SHIP_STATE.stat().st_mtime
    except OSError:
        return False
    return age < SHIP_MAX_S and _alive(int(doc.get("pid") or 0) or None)


def capture_path(session_id: str, surface_id: str = "claude") -> Path:
    import hashlib
    scope = f"{surface_id}\0{session_id}"
    return HUB / "_registry" / "fames-hot" / f"capture-{hashlib.sha256(scope.encode('utf-8')).hexdigest()[:24]}.json"


def _captures(session_id: str) -> list[dict]:
    rows = _read(capture_path(session_id)).get("captures")
    return rows if isinstance(rows, list) else []


def active_captures(session_id: str, now: float | None = None) -> list[dict]:
    now = now if now is not None else _now()
    return [c for c in _captures(session_id) if c.get("state") == "active" and float(c.get("until") or 0) > now]


def capture_add(session_id: str, name: str, file: str = "", stale_s: float = 90.0, check_every_s: float = 0.0,
                hours: float = 3.0) -> dict:
    if not session_id:
        raise ValueError("no session id: run inside a Claude conversation (CLAUDE_CODE_SESSION_ID) or pass --session")
    if not file and not check_every_s:
        raise ValueError("a capture watch needs --file (a file that grows while it captures) or --check-every-s")
    if file and not Path(file).exists():
        raise ValueError(f"--file {file} does not exist yet: start the capture first, then register it")
    now = _now()
    size = _size(Path(file)) if file else 0
    entry = {"name": name, "file": file or None, "stale_s": float(stale_s), "check_every_s": float(check_every_s),
             "until": now + hours * 3600, "added": _iso(now), "state": "active", "last_size": size,
             "last_growth": now, "last_check": now, "last_alert": 0.0}
    rows = [c for c in _captures(session_id) if c.get("name") != name] + [entry]
    _write(capture_path(session_id), {"session_id": session_id, "captures": rows})
    return entry


def capture_done(session_id: str, name: str) -> bool:
    rows = _captures(session_id)
    hit = False
    for c in rows:
        if c.get("name") == name and c.get("state") == "active":
            c.update({"state": "done", "ended": _iso()})
            hit = True
    if hit:
        _write(capture_path(session_id), {"session_id": session_id, "captures": rows})
    return hit


def capture_due(session_id: str, now: float | None = None) -> str:
    """The alert text when a registered capture stalled or its check is due ("" when all is well); state written back."""
    now = now if now is not None else _now()
    rows = _captures(session_id)
    alerts, changed = [], False
    for c in rows:
        if c.get("state") != "active":
            continue
        if float(c.get("until") or 0) <= now:
            c.update({"state": "expired", "ended": _iso(now)})
            changed = True
            continue
        name = c.get("name")
        if c.get("file"):
            size = _size(Path(c["file"]))
            if size != c.get("last_size"):
                c.update({"last_size": size, "last_growth": now})
                changed = True
            idle = now - float(c.get("last_growth") or now)
            if idle > float(c.get("stale_s") or 90) and now - float(c.get("last_alert") or 0) > float(c.get("stale_s") or 90):
                alerts.append(f"F1S CAPTURE STALLED — {name}: {c['file']} has not grown for {idle:.0f} s "
                              f"(still {size} bytes). Recover it now (restart the recorder, re-join, switch source), "
                              "confirm the file grows again, and tell the operator in this conversation right away.")
                c["last_alert"] = now
                changed = True
        every = float(c.get("check_every_s") or 0)
        if every and now - float(c.get("last_check") or now) >= every:
            alerts.append(f"F1S CAPTURE CHECK — {name}: verify now that it is still capturing (read its progress: "
                          "line count, file size, the page itself). If it stalled, recover it and tell the operator; "
                          f"then end the turn — you are woken again in {every:.0f} s.")
            c["last_check"] = now
            changed = True
    if changed:
        _write(capture_path(session_id), {"session_id": session_id, "captures": rows})
    return "\n".join(alerts)


_BYTES_MEMO: dict = {}     # path -> ((mtime_ns, size), bytes); dropped by _drop_bytes() so no waiter keeps the order files in RAM


def _bytes(path: Path) -> bytes:
    """path.read_bytes(), but one read per (mtime_ns, size): orders_sig, contract_sig and order_index read the same order
    files in a row (3 x 1.8 MB for ai_trader on every waiter start and every settle)."""
    st = path.stat()
    key = (st.st_mtime_ns, st.st_size)
    hit = _BYTES_MEMO.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    data = path.read_bytes()
    _BYTES_MEMO[str(path)] = (key, data)
    return data


def _drop_bytes() -> None:
    _BYTES_MEMO.clear()


def orders_sig(hook, seat: str) -> str:
    """This seat's curator orders alone: the part of the contract an idle conversation has work to do on."""
    import hashlib
    digest = hashlib.sha256()
    try:
        orders = list(hook._orders_files(seat)) if seat else []
    except Exception:  # noqa: BLE001
        orders = []
    for path in orders:
        try:
            digest.update(_bytes(path))
        except OSError:
            digest.update(b"-")
    return digest.hexdigest()[:16]


def order_rows(hook, seat: str) -> list[str] | None:
    rows = order_titles(hook, seat)
    return None if rows is None else sorted(rows)


def order_titles(hook, seat: str) -> dict | None:
    index = order_index(hook, seat)
    return None if index is None else {k: v["title"] for k, v in index.items()}


def order_index(hook, seat: str) -> dict | None:
    """Key -> order title (empty for a review row). One key per thing in the order store an idle conversation of `seat` has work on: each of its own OPEN orders
    and, for the curator, each other seat's answer waiting for review.  The order files' bytes also change when an
    order is answered, closed or judged, and every such write woke the idle conversations watching the file: measured
    2026-11-11 over two days, live wakes cost ai_darkhero 14.6M, ai_trader 7.8M and ai_nuwa 6.3M Opus-relative tokens
    (f1s_waste), each wake re-reading the whole context.  None = a store this cannot read as orders: the caller wakes
    as before."""
    import hashlib
    if not seat:
        return {}
    try:
        paths = list(hook._orders_files(seat))
    except Exception:  # noqa: BLE001
        return None
    out = {}
    for path in paths:
        try:
            orders = json.loads(_bytes(path).decode("utf-8-sig")).get("orders")
        except OSError:
            continue                                        # no file = no orders
        except (ValueError, AttributeError):
            return None
        if not isinstance(orders, list) or not all(isinstance(o, dict) for o in orders):
            return None
        own = path.stem == seat
        for o in orders:
            status = o.get("status")
            if own and status == "open":
                row = ["open", o.get("n"), o.get("issued_at"), o.get("reopened_at"), o.get("do"), o.get("freeze"), o.get("forbid")]
                if o.get("wake_at"):
                    row.append(o["wake_at"])                # curator_orders.nudge_unclaimed: nobody took it or its owner went silent
            elif not own and status in ("done", "cannot"):
                row = ["answer", o.get("n"), status, (o.get("answer") or {}).get("at")]
            else:
                continue
            key = hashlib.sha256(json.dumps([path.stem, *row], ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:16]
            out[key] = {"title": str(o.get("title") or "") if own else "", "n": o.get("n"),
                        "routine": own and o.get("routine") is True and not (o.get("owner") or {}).get("session")
                        and not o.get("reopened_at") and isinstance(o.get("n"), int),
                        "ledger": bool(o.get("ledger")),
                        # station_route inputs (2026-12-04): an own open order, whether a chat owns it, a freeze
                        "open": own and status == "open", "freeze": bool(o.get("freeze")),
                        "unowned": own and not (o.get("owner") or {}).get("session"),
                        "reopened": bool(o.get("reopened_at")),
                        "capped": int((o.get("station_failures") or {}).get("count") or 0) >= STATION_FAIL_MAX,
                        # a machine-issued series order (rlz_chain) a lean station may take: routed like a routine one
                        # while no chat owns it and the station has not failed it twice. Measured 2026-12-04 over 7
                        # days: 264 RLZ orders carried neither flag, so the 80K gate never applied and they woke
                        # conversations at 231K-310K Opus-relative tokens per turn (132.6M of 298M wake tokens).
                        "station": own and o.get("station") is True and not (o.get("owner") or {}).get("session")
                        and not o.get("reopened_at") and isinstance(o.get("n"), int)
                        and int((o.get("station_failures") or {}).get("count") or 0) < STATION_FAIL_MAX,
                        "not_sessions": list(o.get("not_sessions") or []) if own else [],
                        # another chat holds it and nobody judged that chat silent (no wake_at): its row is not this
                        # chat's work. Measured 2026-11-29 over 3 days: 93 of 318 live wakes ended "#n is owned by
                        # another conversation, read only" (7.7M Opus-relative tokens, mostly the yin chats).
                        "owner": str((o.get("owner") or {}).get("session") or "") if own and not o.get("wake_at") else ""}
    return out


def contract_sig(hook, seat: str) -> str:
    """What an idle conversation must act on: the hot directive, the standing rules and this seat's orders. A release
    that changes none of them (engine code, a version bump) is recorded quietly instead of waking every idle
    conversation; four releases on 2026-10-24 woke each one four times for nothing it had to do."""
    import hashlib
    digest = hashlib.sha256()
    try:
        protocol = json.loads((HUB / "_registry" / "fames-protocol.json").read_text(encoding="utf-8-sig"))
        digest.update(str((protocol.get("unified_entrypoint") or {}).get("hot_directive") or "").encode("utf-8"))
    except (OSError, ValueError, AttributeError):
        digest.update(b"-")
    try:
        orders = list(hook._orders_files(seat))
    except Exception:  # noqa: BLE001 - a hook without the orders store still has a directive and rules
        orders = []
    # f1s_daily.py's live.md (operator 2026-10-27 「動態作用回所有正在跑的對話」) wakes idle conversations once a day.
    for path in [HUB / "_registry" / "rules-blueprint.json", HUB / "_registry" / "f1s-daily" / "live.md", *orders]:
        try:
            digest.update(_bytes(path))
        except OSError:
            digest.update(b"-")
    return digest.hexdigest()[:16]


def _thrash_tail(path: Path) -> bool:
    """True when the transcript's last real turn ended on Claude Code's own autocompact-thrash stop."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - THRASH_TAIL_BYTES))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return False
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        kind = row.get("type")
        if kind == "user" and not row.get("isMeta"):
            return False
        if kind == "assistant":
            content = (row.get("message") or {}).get("content")
            first = content[0] if isinstance(content, list) and content else {}
            return isinstance(first, dict) and str(first.get("text") or "").startswith(THRASH_TEXT)
    return False


_THRASH_MEMO: dict = {}   # path -> ((mtime_ns, size), stopped-on-thrash)


def thrash_stuck(now: float | None = None) -> list[str]:
    """Transcripts of the last day stopped by the thrash guard. They wait for a person until the process restarts."""
    now = now if now is not None else _now()
    found = []
    try:
        for path in CLAUDE_PROJECTS.glob("*/*.jsonl"):
            st = path.stat()
            if now - st.st_mtime > THRASH_WINDOW_S:
                continue
            key = (st.st_mtime_ns, st.st_size)       # the tail verdict only changes when the file does
            memo = _THRASH_MEMO.get(str(path))
            if memo is None or memo[0] != key:
                memo = (key, _thrash_tail(path))
                _THRASH_MEMO[str(path)] = memo
            if memo[1]:
                found.append(path.stem)
    except OSError:
        pass
    return sorted(found)


def handed_over(stems: list[str]) -> set[str]:
    """The stuck transcripts whose desktop conversation is already archived: the hand-over is done, nobody has to act.
    2026-11-28: sdnext_a770 61d746cd and ai_theater 599be194 were archived with successors running and still woke the
    curator. Read only when something is stuck; an unreadable app directory hands over nothing."""
    want, done = set(stems), set()
    try:
        for path in APP_SESSIONS.glob("*/*/local_*.json"):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(row, dict) and row.get("isArchived") and row.get("cliSessionId") in want:
                done.add(row["cliSessionId"])
    except OSError:
        pass
    return done


def thrash_due(seat: str, curator: str, now: float | None = None) -> str:
    """For the curator seat: the reopen instruction for a stopped session, per session at most once per THRASH_ALERT_EVERY_S."""
    if not seat or seat != curator:
        return ""
    now = now if now is not None else _now()
    state = _read(THRASH_STATE)
    due = [s for s in thrash_stuck(now) if now - float(state.get(s) or 0) >= THRASH_ALERT_EVERY_S]
    if due:
        gone = handed_over(due)
        due = [s for s in due if s not in gone]
    if not due:
        return ""
    _write(THRASH_STATE, {**{k: v for k, v in state.items() if now - float(v or 0) < THRASH_WINDOW_S}, **{s: now for s in due}})
    return ("F1S SESSION STUCK — autocompact thrash stopped transcript " + ", ".join(due) + " (under ~/.claude/projects). A "
            "running process keeps the compaction trigger it started with, and only a new process reads the current one. "
            "Hand it over now (sdnext_a770 2026-11-18: a reopened thrashing context thrashed again): find its local_ id and "
            "cwd in list_sessions, run `python C:/ai_workspace/_skill/engines/curator_orders.py rollover-brief --seat <seat> "
            "--session <transcript id>` (it parks the seat and prints the hand-over prompt), start a new conversation in that "
            "cwd with that prompt (a main chat's successor takes its title and Fable, f1s_tiers.py), run "
            "session-consolidate.py absorb --seat <seat>, then archive_session the stuck one. Tell the operator which seat moved.")


def reason_due(seat: str, curator: str, session_id: str, now: float | None = None, context: int = 0) -> str:
    """For the curator seat: the five-axis brief f1s_reason keeps, handed to the conversation that holds the reasoning
    loop (operator 2026-11-12 「這個對話建立一個持續且動態的推理…來動態升級整個f1s」).  f1s_reason.due bounds it: one
    conversation, at most one wake per EVERY_S, and only when something came in.  A broken engine never costs the waiter."""
    if not seat or seat != curator:
        return ""
    over = station_over_tokens()
    if over and context >= over:
        return ""                                          # a wake here re-reads the whole chat: a lean chat takes the cycle
    try:
        import f1s_reason
        if str(f1s_reason.load().get("session") or ""):
            f1s_reason.refresh(now)
        return f1s_reason.due(session_id, now)
    except Exception:
        return ""


def article_loop_due(seat: str, curator: str, session_id: str, now: float | None = None) -> str:
    """For the curator seat: the batch f1s_apply.loop_tick prepared, handed to one conversation once."""
    if not seat or seat != curator:
        return ""
    state = _read(ARTICLE_LOOP)
    due = state.get("due")
    if not isinstance(due, dict) or not due.get("text") or due.get("delivered_at"):
        return ""
    now = now if now is not None else _now()
    pin = str(state.get("session") or "")
    if pin and pin != session_id and now - float(due.get("at") or now) < ARTICLE_LOOP_PIN_S:
        return ""
    rows = _apply_ledger(ARTICLE_STORE).get("techniques") or {}
    if due.get("rows") and all(r in rows and (rows[r].get("seat") != curator or rows[r].get("status") != "new") for r in due["rows"]):
        state["due"] = None   # closed while it waited (2026-11-04: 8 rows closed four minutes before the wake): not a turn, and no verdict on its yield
        _write(ARTICLE_LOOP, state)
        return ""
    due.update(delivered_at=now, session=session_id)
    _write(ARTICLE_LOOP, state)
    return due["text"]


def hardware_due(seat: str, curator: str, now: float | None = None) -> str:
    """For the curator seat only: the alert text when the newest sensor-log segment is older than HW_STALE_S
    (at most once per HW_ALERT_EVERY_S across curator conversations); "" otherwise."""
    if not seat or seat != curator:
        return ""
    if not Path(HW_RING.anchor).exists():      # host without the sensor drive (scar3: no D:, local curator ai_scar3)
        return ""
    now = now if now is not None else _now()
    try:
        newest = max((p for p in HW_RING.glob("hwlog-*.csv")), key=lambda p: p.stat().st_mtime)
        age, name = now - newest.stat().st_mtime, newest.name
    except (ValueError, OSError):
        age, name = float("inf"), "none"
    if age <= HW_STALE_S:
        return ""
    state = _read(HW_STATE)
    if now - float(state.get("last_alert") or 0) < HW_ALERT_EVERY_S:
        return ""
    _write(HW_STATE, {"last_alert": now, "at": _iso(now), "age_s": None if age == float("inf") else round(age),
                      "newest": name})
    shown = "no segment at all" if age == float("inf") else f"{age / 60:.0f} min (newest {name})"
    return ("F1S HARDWARE WATCH — the sensor log D:\\__hwlog has not been written for " + shown + ". Without it "
            "load_grant refuses every grant and a power loss leaves no record (2026-10-21..24: 3 days unrecorded). "
            "Restore it now: read ai_darkhero/tray/state/hw_csv_logger.json and tray/logs/hw_csv_logger.log for the "
            "lifecycle and reason, heal it (tray heal, or C:\\ai_workspace\\ai_darkhero\\rust\\target\\deploy\\"
            "hwlog_autostart.exe --request-restart), read back a segment younger than 10 s, and tell the operator.")


_CO_MEMO: list = []        # [(mtime_ns, size), module]


def _curator_orders():
    """curator_orders.py loaded by path, once per file version: the two polls that ask it every 5 s exec'd its 80 KB
    source (and its imports) each time. A new file version (mtime_ns, size) is loaded fresh, so a 70 h waiter still
    sees new code."""
    path = HUB / "_skill" / "engines" / "curator_orders.py"
    key = _stat_key(path)
    if _CO_MEMO and key is not None and _CO_MEMO[0] == (str(path), key):
        return _CO_MEMO[1]
    spec = importlib.util.spec_from_file_location("f1s_live_curator_orders_poll", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _CO_MEMO[:] = [(str(path), key), mod] if key is not None else []
    return mod


def rollover_due(seat: str, session_id: str) -> str:
    """The wake text when this conversation armed a rollover (curator_orders.py rollover-brief --arm) and cleared
    itself: Claude Code wakes the cleared conversation with it, so the hand-over starts without anyone typing. Exempt
    from the cold gate and the daily cap's purpose: it is one wake into an empty context. "" otherwise; never raises."""
    if not seat or not session_id:
        return ""
    try:
        mod = _curator_orders()
        return str(mod.rollover_wake_text(seat, session_id) or "")
    except Exception:  # noqa: BLE001
        return ""


IDLE_ROLLOVER_S = 90.0  # a finished fat turn waits this long (the operator may type first) before its roll-over wake


def idle_rollover_due(seat: str, session_id: str, transcript: Path, idle_s: float, done: bool) -> str:
    """operator 2026-11-20 「為啥現在又有對話不會自動壓縮?」: the ROLL OVER line rode typed prompts only, so a chat that
    finished a turn at 180K-198K sat there (below Claude Code's own compaction) until the operator came back, and a
    chat that got the line while wrapping up (ai_trader 69f7f0fe, 2026-11-19 21:03) ran wrap_up and stopped. One wake
    per conversation, while the cache is still warm (the wake re-reads at 0.1x), with the roll-over steps: the
    conversation hands over and clears itself without anyone typing. `live_wake.idle_rollover: false` switches it off.
    "" under the line, already armed, already woken once, cold, or on any error."""
    if done or not seat or not session_id or idle_s < IDLE_ROLLOVER_S:
        return ""
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig")).get("live_wake") or {}
        if cfg.get("idle_rollover", True) is False:
            return ""
    except (OSError, ValueError, AttributeError):
        pass
    cold = cold_after_s()
    if cold and idle_s > cold:
        return ""                                          # cache gone: the next typed prompt carries the line
    if rollover_armed(seat):
        return ""
    context = context_tokens(transcript, settled=True)
    if not context:
        return ""
    try:
        mod = _curator_orders()
        line = str(mod.handoff_line(seat, session_id, context=context) or "")
    except Exception:  # noqa: BLE001
        return ""
    if not line.startswith("ROLL OVER"):
        return ""
    return ("IDLE ROLL OVER: the last turn ended above the roll-over line and nobody has typed since. Hand over now, "
            "while the cache is warm, and do no new work here. " + line)


WAKE_ROLLOVER_SEATS = ("ai_photo", "ai_theater")      # `live_wake.wake_rollover_seats`: ["*"] = every seat, [] = off


def wake_rollover_due(seat: str, session_id: str, transcript: Path, done: bool) -> str:
    """yin 2026-11-28: an order wake that lands in a chat over the FAT CHAT line (`handoff_over_k`, 150K) re-reads all of
    it for every call of the order's work (over-150K share 15% of the other cwds' spend on 11-28). For the listed seats
    the wake instead carries the existing roll-over steps at that line: the chat hands over, and the cleared chat gets
    the same open orders on its first prompt (every prompt carries the seat's orders), so no work is dropped. Once per
    conversation, like the idle roll-over; "" under the line, off, already armed, already used, or on any error."""
    if done or not seat or not session_id:
        return ""
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig")).get("live_wake") or {}
    except (OSError, ValueError, AttributeError):
        cfg = {}
    seats = cfg.get("wake_rollover_seats", list(WAKE_ROLLOVER_SEATS))
    if not isinstance(seats, list) or not ("*" in seats or seat in seats) or rollover_armed(seat):
        return ""
    context = context_tokens(transcript, settled=True)
    try:
        mod = _curator_orders()
        over = int(float(cfg.get("handoff_over_k", mod.HANDOFF_OVER_K)) * 1000)
        if not over or context <= over:
            return ""
        line = str(mod.handoff_line(seat, session_id, context=context, over=over, rollover=over) or "")
    except Exception:  # noqa: BLE001
        return ""
    if not line.startswith("ROLL OVER"):
        return ""
    return ("WAKE ROLL OVER: new orders arrived for this seat while this chat holds more than the FAT CHAT line. Hand "
            "over now and do not start the orders here; the cleared chat receives the same open orders at its first "
            "prompt. " + line)


START_GRACE_S = 8.0     # the SessionStart hooks inject the brief and a typed first prompt lands within this
START_WAIT_S = 120.0    # the cleared conversation's transcript may appear only at its first row


def rollover_armed(seat: str, now: float | None = None) -> bool:
    """A fresh armed hand-over for `seat` exists: a stat and one small read, so every other SessionStart exits at once."""
    doc = _read(HUB / "_registry" / "fames-hot" / f"rollover-{seat}.json")
    now = _now() if now is None else now
    try:
        return bool(doc) and now - float(doc.get("armed_at") or 0) <= 600
    except (TypeError, ValueError):
        return False


def rollover_rewake_due(seat: str, session_id: str) -> str:
    """curator_orders.rollover_rewake_text, loaded by path; "" on any error."""
    if not seat or not session_id:
        return ""
    try:
        spec = importlib.util.spec_from_file_location("f1s_live_curator_orders_rewake",
                                                      HUB / "_skill" / "engines" / "curator_orders.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return str(mod.rollover_rewake_text(seat, session_id) or "")
    except Exception:  # noqa: BLE001
        return ""


def start(doc: dict, *, hook=None, grace_s: float = START_GRACE_S, poll_s: float = 2.0, wait_s: float = START_WAIT_S,
          sleep=time.sleep) -> tuple[int, str]:
    """(exit code, wake text) for the SessionStart asyncRewake hook: a conversation that a full one cleared to hand
    over to (curator_orders.py rollover-brief --arm, then clear_session "self") gets its first turn without anyone
    typing. Claude Code wakes an idle conversation when an asyncRewake hook exits 2, SessionStart included (proved
    2026-11-19: a headless claude.exe 2.1.325 with no user message answered a SessionStart asyncRewake hook's text).
    No armed hand-over, a resumed or compacted start, a typed first prompt, or a conversation that is not the cleared
    one -> exit 0 at once. Never raises."""
    session_id = str(doc.get("session_id") or "")
    if (not session_id or doc.get("agent_id") or str(doc.get("source") or "") not in ("startup", "clear")
            or not enabled() or os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0"):
        return 0, ""
    hook = hook or load_hook()
    seat, _cwd = hook._session_seat(doc, None)
    if not seat or not enabled(seat) or not rollover_armed(seat):
        return 0, ""
    sleep(grace_s)
    transcript = Path(str(doc.get("transcript_path") or ""))
    claude_pid = int(os.environ.get("CLAUDE_PID") or 0) or _claude_ancestor()
    waited = 0.0
    while True:
        if transcript.is_file() and turned_active(transcript, 0):
            return 0, ""                                   # someone typed (or a turn runs): that turn carries the brief
        if not _alive(claude_pid):
            return 0, ""
        text = rollover_rewake_due(seat, session_id)
        if text or waited >= wait_s:
            return (2, text) if text else (0, "")
        if not transcript.is_file():
            # no row yet is the normal idle state of a cleared conversation; one look is enough
            return 0, ""
        sleep(poll_s)
        waited += poll_s


def review_batch() -> int:
    """How many fresh-evidence answers wake the curator together; `live_wake.review_batch: 0` = each answer wakes."""
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig")).get("live_wake") or {}
        return int(cfg.get("review_batch", 8))
    except (OSError, ValueError, AttributeError, TypeError):
        return 8


def review_queue() -> list | None:
    """The answered orders waiting for the curator as [seat, n, status, answer time] rows; None when unreadable."""
    try:
        spec = importlib.util.spec_from_file_location("f1s_live_curator_orders",
                                                      HUB / "_skill" / "engines" / "curator_orders.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # wake_queue is empty while only answers with fresh evidence wait (they ride the next prompt, in one batch)
        return [[s, o.get("n"), o.get("status"), (o.get("answer") or {}).get("at")] for s, o in mod.wake_queue(review_batch())]
    except Exception:  # noqa: BLE001 - no queue known: claim_review wakes as before
        return None


def review_owner() -> str:
    """The conversation registered for the review queue (curator_orders.reviewer), or "" when none or unreadable."""
    try:
        spec = importlib.util.spec_from_file_location("f1s_live_curator_orders",
                                                      HUB / "_skill" / "engines" / "curator_orders.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return str(mod.reviewer() or "")
    except Exception:  # noqa: BLE001 - no owner known: any curator chat may claim, as before
        return ""


def claim_review(session_id: str, now: float | None = None, sleep=time.sleep) -> bool:
    """True when this conversation takes the curator review queue: it is not empty and no other conversation claimed
    the same queue in the last REVIEW_LEASE_S. Two waiters claiming at once: the last write stands, and only its owner
    finds itself on the re-read. An unreadable queue or claim file -> True (wake as before)."""
    import hashlib
    owner = review_owner()
    if owner and session_id != owner:
        return False                                       # the queue has an owner (`review --take`): only that chat wakes
    queue = review_queue()
    if queue is None:
        return True
    if not queue:
        return False
    now = now if now is not None else _now()
    key = hashlib.sha256(json.dumps(queue, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    held = _read(REVIEW_CLAIM)
    if held.get("key") == key and (held.get("session") == session_id or now - float(held.get("at") or 0) < REVIEW_LEASE_S):
        # 2026-11-22: the same unchanged queue re-woke the curator after every lease expiry and every order-file touch
        # (claim, deliver, close): 16 of 28 curator live wakes in a day ran no tool. A queue this conversation already
        # took is not woken for again; it rides the next prompt. A new answer changes the key and wakes once.
        return False
    try:
        _write(REVIEW_CLAIM, {"key": key, "session": session_id, "at": now, "iso": _iso(now), "queue": queue})
        sleep(REVIEW_CONFIRM_S)
        return _read(REVIEW_CLAIM).get("session") == session_id
    except OSError:
        return True


def claim_orders(seat: str, keys, session_id: str, now: float | None = None, sleep=time.sleep) -> bool:
    """True when this conversation takes the new open orders `keys` of `seat`: no other conversation claimed the same
    set in the last ORDER_LEASE_S. 2026-11-28: one new order woke every idle chat of its seat at once (jci_taipei
    16:03 UTC, five chats for one self-review; 44 of 94 (cwd, order) pairs woke more than once in two days). The others
    get the order on their next prompt. A re-stamped or reissued order changes the key and wakes one chat again.
    One file per seat so two seats claiming at once cannot overwrite each other; unreadable -> True (wake as before)."""
    import hashlib
    keys = sorted(str(k) for k in keys or ())
    if not seat or not keys:
        return True
    now = now if now is not None else _now()
    path = HUB / "_registry" / "fames-hot" / f"order-claim-{seat}.json"
    key = hashlib.sha256(json.dumps(keys).encode("utf-8")).hexdigest()[:16]
    held = _read(path)
    if held.get("key") == key and (held.get("session") == session_id or now - float(held.get("at") or 0) < ORDER_LEASE_S):
        return held.get("session") == session_id
    try:
        _write(path, {"key": key, "session": session_id, "at": now, "iso": _iso(now), "rows": keys})
        sleep(REVIEW_CONFIRM_S)
        return _read(path).get("session") == session_id
    except OSError:
        return True


def _recent_wakes(state: dict, now: float) -> list[float]:
    return [float(w) for w in state.get("wakes") or [] if now - float(w) < 86400]


def wait(doc: dict, *, hook=None, poll_s: float = POLL_S, grace_s: float = GRACE_S, settle_s: float = SETTLE_S,
         lifetime_s: float = LIFETIME_S, sleep=time.sleep) -> tuple[int, str]:
    """(exit code, wake text). 2 = wake the model with the text; 0 = end quietly."""
    session_id = str(doc.get("session_id") or "")
    if not session_id or doc.get("agent_id") or not enabled():
        return 0, ""
    if session_id in (_read(HUB / "_registry" / "f1s-session-scope.json").get("sessions") or {}):
        return 0, ""    # curator_orders.out_of_scope: a one-job conversation is not woken for F1S upgrades or the queue
    if os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
        # An unattended `claude -p` run (entrypoint sdk-cli) has nobody to wake, and the CLI waits for its async
        # hooks before it exits: on 2026-10-24 f1s-evolve's curator run (pid 51376) stayed alive behind this waiter
        # and its caller hung 25 min past its own 900 s timeout. Only attended conversations wait.
        return 0, ""
    hook = hook or load_hook()
    surface_id = "open-agent-standard" if str(doc.get("turn_id") or "").strip() else "claude"
    transcript = Path(str(doc.get("transcript_path") or ""))
    record = hook._midturn_record(surface_id, session_id)
    seat, cwd = hook._session_seat(doc, record)
    if not enabled(seat):
        return 0, ""
    try:
        curator = hook._seat_for_cwd(str(HUB))
    except Exception:  # noqa: BLE001 - no curator known: no hardware watch, nothing else changes
        curator = ""
    sig_seat = str(record.get("seat") or "") if record else seat
    if record and not sig_seat and seat and not hook._midturn_pending(surface_id, session_id):
        # A record without the seat (made before the ledger fields, or kept through machine-event turns, which record
        # nothing) watches the F1S files only, so an order would never wake it. Nothing is pending on those files and
        # every prompt carries the seat's orders: re-record with the seat so its orders are watched from here on.
        hook._midturn_changed(surface_id, session_id, record_only=True, seat=seat, cwd=cwd, event="Stop")
        sig_seat = seat
    path = wait_path(hook, surface_id, session_id)
    prior = _read(path)
    token = uuid.uuid4().hex
    start = _now()
    pending = hook._midturn_pending(surface_id, session_id, seat=sig_seat)
    state = {"token": token, "pid": os.getpid(), "session_id": session_id, "seat": seat, "surface": surface_id,
             "started": _iso(start), "state": "waiting", "wakes": _recent_wakes(prior, start),
             "claude_pid": int(os.environ.get("CLAUDE_PID") or 0) or _claude_ancestor(), "transcript": str(transcript),
             # What it last received: with nothing pending its turn just carried the current contract; with something
             # already pending (it landed after the last tool call) the previous waiter's record, or nothing known.
             # "base" is the same without any orders: equal bases mean only the orders changed.
             "contract": (prior.get("contract") or None) if pending else contract_sig(hook, sig_seat),
             "base": (prior.get("base") or None) if pending else contract_sig(hook, ""),
             "orders": (prior.get("orders") or None) if pending else orders_sig(hook, sig_seat),
             # None = not known: the first change wakes as before
             "order_rows": prior.get("order_rows") if pending else order_rows(hook, sig_seat),
             "idle_rollover": prior.get("idle_rollover"),
             "noops": [float(w) for w in prior.get("noops") or [] if start - float(w) < NOOP_QUIET_S],
             "quiet_until": float(prior.get("quiet_until") or 0), "seen_offset": _size(transcript)}
    worked = ran_tool(transcript, prior["seen_offset"]) if "seen_offset" in prior else None
    if prior.get("state") == "woke" and worked is False:
        state["noops"].append(start)                       # the wake bought nothing
        state["quiet_until"] = start + NOOP_QUIET_S
    elif worked and len(state["noops"]) < 2:
        state["quiet_until"] = 0.0                         # it worked on its own turn: one more wake is worth trying
    _write(path, state)
    _drop_bytes()                                          # the order files are not held between polls

    def finish(code: int, why: str, text: str = "") -> tuple[int, str]:
        current = _read(path)
        if current.get("token") == token:
            state.update({"state": why, "ended": _iso()})
            if code == 2:
                state["wakes"] = state["wakes"] + [_now()]
                state["seen_offset"] = _size(transcript)   # the next waiter judges the woken turn from here
            _write(path, state)
        return code, text

    if (len(state["wakes"]) >= MAX_WAKES_PER_DAY and not active_captures(session_id)
            and _read(HUB / "_registry" / "fames-hot" / f"rollover-{seat}.json").get("session") != session_id):
        return finish(0, "capped")
    sleep(grace_s)
    offset = _size(transcript) if transcript.is_file() else 0
    while True:
        if _read(path).get("token") != token:
            return 0, ""                                   # a newer waiter owns this conversation now
        if code_changed():
            return finish(3, "handoff")                    # main() reruns this doc on the new code
        if transcript.is_file() and _size(transcript) > offset and turned_active(transcript, offset):
            return finish(0, "active")
        if not _alive(state.get("claude_pid")):
            return finish(0, "host_gone")
        if not enabled(seat):
            return finish(0, "disabled")
        if _now() - start > lifetime_s:
            return finish(0, "expired")
        alert = rollover_due(seat, session_id)
        if alert:
            return finish(2, "rollover", alert)
        alert = capture_due(session_id)
        if alert:
            return finish(2, "capture", alert)
        alert = idle_rollover_due(seat, session_id, transcript, _now() - start + grace_s, bool(state.get("idle_rollover")))
        if alert:
            state["idle_rollover"] = _iso()                # once per conversation: a refusal is not repeated
            return finish(2, "idle_rollover", alert)
        alert = hardware_due(seat, curator)
        if alert:
            return finish(2, "hardware", alert)
        alert = thrash_due(seat, curator)
        if alert:
            return finish(2, "thrash", alert)
        alert = article_loop_due(seat, curator, session_id)
        if alert:
            return finish(2, "article_loop", alert)
        alert = reason_due(seat, curator, session_id, context=context_tokens(transcript) if seat and seat == curator else 0)
        if alert:
            return finish(2, "reason", alert)
        if hook._midturn_pending(surface_id, session_id, seat=sig_seat) and not shipping():
            settled, last, ready = _now(), hook._midturn_sig(sig_seat), True
            while True:
                sleep(settle_s)
                if shipping():
                    ready = False                          # a ship started: the outer loop waits for it to end
                    break
                sig = hook._midturn_sig(sig_seat)
                if sig == last or _now() - settled > SETTLE_MAX_S:
                    break
                last = sig
            if ready:
                if transcript.is_file() and _size(transcript) > offset and turned_active(transcript, offset):
                    return finish(0, "active")
                contract, base = contract_sig(hook, sig_seat), contract_sig(hook, "")
                orders = orders_sig(hook, sig_seat)
                review_only = bool(sig_seat) and sig_seat == curator and contract != state["contract"] and base == state["base"]
                directive_only = contract != state["contract"] and orders == state.get("orders") and not review_only
                index, known = order_index(hook, sig_seat), state.get("order_rows")
                titles = None if index is None else {k: v["title"] for k, v in index.items()}
                rows = None if titles is None else sorted(titles)
                grew = rows is None or known is None or bool(set(rows) - set(known))
                fresh = [] if index is None or known is None else [index[k] for k in set(index) - set(known)
                                                                  if index[k].get("title")]
                barred = [] if index is None or known is None else [k for k in set(index) - set(known)
                                                                   if session_id in index[k].get("not_sessions", [])
                                                                   or index[k].get("owner") not in (None, "", session_id)]
                if contract == state["contract"]:
                    text = ""
                elif _now() < state["quiet_until"] and noop_quiet() and other_waiter(sig_seat, session_id):
                    text = ""                              # its last wake ran no tool: another chat, or its next prompt
                    state["noop_held"] = int(state.get("noop_held") or 0) + 1
                elif barred and len(barred) == len(set(index) - set(known)) and base == state["base"]:
                    state["owned_held"] = int(state.get("owned_held") or 0) + 1
                    text = ""                              # only orders this chat refused for its role (rlz_chain
                                                           # not_sessions, ai_theater#79 2026-11-27): another chat takes them
                elif not grew and not review_only and not (directive_only and upgrade_wake()):
                    # nothing new to act on: an order was answered, closed or judged, alone or together with an upgrade
                    # (2026-11-19: 77 of 340 live wakes in two days ran no tool at 177K average context; the upgrade
                    # rides the next prompt, as an upgrade alone already does)
                    text = ""
                elif review_only and not claim_review(session_id, sleep=sleep):
                    text = ""                              # another curator chat took this review
                elif directive_only and not upgrade_wake():
                    text = ""                              # an upgrade alone: the next prompt carries it, no wake
                elif holds_apply(sig_seat) and base == state["base"] and cold_deferrable(titles, known, _now() - start):
                    text = ""                              # cache gone, only self-review/prune: the next prompt carries it
                    state["cold_held"] = int(state.get("cold_held") or 0) + 1
                elif (route := station_route(index, known, context_tokens(transcript))) is not None:
                    text = ""                              # too large to wake for a routine order: a lean station does it
                                                           # (also when an upgrade came with it: the next prompt carries that)
                    for n in route[0]:
                        try:
                            spawn_station(sig_seat, cwd, n)
                        except OSError:
                            pass                           # the order stays open: the next prompt carries it
                    state["station_sent"] = int(state.get("station_sent") or 0) + len(route[0])
                    state["station_held"] = int(state.get("station_held") or 0) + route[1]
                elif (fresh and not review_only and base == state["base"] and not directive_only
                      and not claim_orders(sig_seat, set(index) - set(known), session_id, sleep=sleep)):
                    text = ""                              # another idle chat of this seat took these new orders
                    state["order_claimed"] = int(state.get("order_claimed") or 0) + 1
                elif (fresh and not review_only and base == state["base"]
                      and (roll := wake_rollover_due(sig_seat, session_id, transcript, bool(state.get("idle_rollover"))))):
                    text = roll                            # the order goes to the cleared chat, not this fat one
                    state["idle_rollover"] = _iso()
                else:
                    text = hook.live_update(doc, event="IdleWake", watch_seat=sig_seat)
                    if not text and fresh:
                        # 2026-11-27 ai_career#95: a released order was re-stamped, the row key grew, and the shared
                        # update text still came back empty (its delivery ledger already held the lines), so the
                        # waiter recorded IdleQuiet and the chat never heard of the order. A new own open order
                        # always wakes: its text goes out whole.
                        text = hook._curator_orders(sig_seat, session_id)
                        hook._midturn_changed(surface_id, session_id, record_only=True, seat=sig_seat, cwd=cwd,
                                              event="IdleWake")
                note_decision(seat, session_id, grew=grew, fresh=len(fresh), woke=bool(text))
                state["contract"], state["base"], state["orders"], state["order_rows"] = contract, base, orders, rows
                _drop_bytes()
                if text:  # a hand-over must not carry HEAD's "answer any open curator order now"
                    return finish(2, "woke", text if text.startswith("WAKE ROLL OVER") else HEAD + "\n" + text)
                # Nothing it must act on (or nothing to say): record it, or the same change re-enters the settle loop
                # forever; the next prompt still carries the new version line.
                hook._midturn_changed(surface_id, session_id, record_only=True, seat=sig_seat, cwd=cwd, event="IdleQuiet")
                if _read(path).get("token") == token:
                    _write(path, state)
        sleep(poll_s)


def status() -> list[dict]:
    hook = load_hook()
    root = HUB / "_registry" / "fames-hot"
    rows = []
    sigs: dict[str, str] = {}
    for rec_path in sorted(root.glob("midturn-*.json")):
        rec = _read(rec_path)
        session_id = rec.get("session_id")
        if not session_id or rec.get("agent_id") or not SESSION_ID.match(str(session_id)):
            continue                                       # legacy record, a subagent, or a synthetic probe session
        seat = str(rec.get("seat") or "")
        if seat not in sigs:
            sigs[seat] = hook._midturn_sig(seat)
        waiter = _read(rec_path.with_name(rec_path.name.replace("midturn-", "wait-", 1)))
        rows.append({"session_id": session_id, "seat": seat or None, "surface": rec.get("surface"),
                     "delivered_at": rec.get("at"), "current": rec.get("sig") == sigs[seat],
                     "waiter": waiter.get("state"), "waiter_started": waiter.get("started"),
                     "wakes_24h": len(_recent_wakes(waiter, _now()))})
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("wait")
    sub.add_parser("start")
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")
    cp = sub.add_parser("capture")
    cp.add_argument("action", choices=("add", "done", "list"))
    cp.add_argument("--name", default="")
    cp.add_argument("--file", default="")
    cp.add_argument("--stale-s", type=float, default=90.0)
    cp.add_argument("--check-every-s", type=float, default=0.0)
    cp.add_argument("--hours", type=float, default=3.0)
    cp.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
    a = ap.parse_args(argv)
    if a.cmd == "capture":
        if a.action == "list":
            print(json.dumps(_captures(a.session), ensure_ascii=False, indent=1))
            return 0
        if not a.name:
            print("capture: --name is required", file=sys.stderr)
            return 2
        try:
            if a.action == "add":
                entry = capture_add(a.session, a.name, a.file, a.stale_s, a.check_every_s, a.hours)
                print(json.dumps({"ok": True, "watching": entry}, ensure_ascii=False))
            else:
                print(json.dumps({"ok": capture_done(a.session, a.name)}, ensure_ascii=False))
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        return 0
    if a.cmd == "status":
        rows = status()
        if a.json:
            print(json.dumps(rows, ensure_ascii=False, indent=1))
        else:
            behind = [r for r in rows if not r["current"]]
            print(f"f1s_live: {len(rows)} conversations in the ledger, {len(behind)} behind the current contract, "
                  f"{sum(1 for r in rows if r['waiter'] == 'waiting')} waiting idle")
            for r in rows:
                print(f"  {r['session_id'][:8]} {str(r['seat']):<14} {'current' if r['current'] else 'BEHIND':<8} "
                      f"waiter={r['waiter']} wakes_24h={r['wakes_24h']} delivered={r['delivered_at']}")
        return 0
    try:
        raw = sys.stdin.buffer.read().decode("utf-8-sig", "replace") if sys.stdin else ""
        doc = json.loads(raw) if raw.strip() else {}
        doc = doc if isinstance(doc, dict) else {}
        if a.cmd == "wait":
            try:        # a turn just ended: the weekly-usage band recomputes in the background when over 10 min old
                import subprocess as _sp  # GB-5: f1s_usage.refresh_if_stale -> hub.exe usage refresh-if-stale
                _sp.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "rust", "target", "deploy", "hub.exe"), "usage", "refresh-if-stale"],
                        capture_output=True, timeout=20, creationflags=0x08000000 if os.name == "nt" else 0)
            except Exception:  # noqa: BLE001
                pass
        code, text = start(doc) if a.cmd == "start" else wait(doc)
    except Exception:
        return 0
    if code == 3 and a.cmd == "wait":
        return handoff(raw.encode("utf-8"))
    if code == 2 and text:
        data = text.encode("utf-8", "replace")
        try:
            sys.stderr.buffer.write(data)
            sys.stderr.flush()
        except Exception:
            try:
                os.write(2, data)
            except OSError:
                return 0
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
