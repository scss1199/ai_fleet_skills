"""f1s_yinyang.py -- the yin-yang pair's judge: the rules live here, not in either chat.

Why (measured 2026-11-22, ai_darkhero): the 11-20 trial ran yin and yang as two Opus chats talking by
session_message; that day session_message turns re-read 79.7M of context and the pair saved 0 net.
The cost was two Opus chats judging by long messages, not the idea.  So:

  yang = the cwd's main chat, or the child chat it gave the goal to (tiers: f1s_tiers.py, operator 2026-12-12).  It
         changes things and commits.
  yin  = this engine's `tick` alone (git_smart runs it after each commit, no chat): the verdict is R1-R5 below, never a
         chat's.  The 2026-11-23 resident yin chat is gone; a result is a ledger row and an order file, not a message.

Precommitted rules (nobody re-argues them per round):
  R1 verifier exit != 0                          -> REJECT
  R2 metric missing or not better than the best   -> REJECT
  R3 two REJECTs in a row                          -> STOP (pair closes; reopen needs a new goal)
  R4 unit=tokens|Mtokens and after 2 rounds the saving per day is below yang's own spend -> STOP
  R5 unit=tokens|Mtokens, ACCEPT, the last two gains shrink (kappa<1) and the whole Aitken tail g2^2/(g1-g2) is below
     this round's spend -> STOP (Krylov.lean: no continuation can pay)
  R2b the gain over the best is below the pair's min_gain (default 1% of |best|) -> REJECT (2026-11-26: +1 test or a
      0.1% line cut was ACCEPTed and kept pairs alive that moved nothing)
  R6 yang spent more than the pair's budget (default 3M weighted tokens) since the last ACCEPT (or since open) and this
      round is not an ACCEPT -> STOP (15 zero-accept pairs spent 29.2M, 37% of all yang spend, two were stopped by hand)
  R7 OPEN/REJECT/BROKEN with no row for 48 h -> STOP on the next tick or `status --expire` (OPEN pairs sat at 0 rounds)
  close_negative (2026-11-26) after any REJECT yang may end the pair: `close <seat> --pair P --negative --why "..."`
      writes the last round's commit, value and verdict as a negative-result receipt (kind=close_negative).  The pair is
      no longer live, so it holds no queue (the next queued goal opens at once) and R7 has nothing left to expire.
      open and queue refuse the same goal with the same metric from then on; a changed goal is a new family.
  BROKEN verifier exit != 0 and no metric in its output: the verifier broke, not the work. Not a REJECT (R3 skips it),
      the pair is held and yang is ordered to fix the verifier (5 pairs had been REJECTed/STOPped by a broken verifier)
  Yang's spend per round is read from its own transcript (f1s_waste.weight), never declared.  The window starts at the
  last round of ANY pair of the seat that billed the same session, so one session's turns are counted once (articles
  and main both showed 5,656,940).  The session is the pair's yang session; when another chat (yin) runs `round`, its
  own spend is recorded as yin_spend.  A commit message with `claim=<n>` is yang's self-claim for calibration.

usage:
  f1s_yinyang.py open  <seat> [--pair NAME] --goal "..." --verify "<cmd>" --metric "<regex with one group>" [--higher-better] [--unit tokens|Mtokens]
  f1s_yinyang.py round <seat> [--pair NAME] --commit <sha>
  f1s_yinyang.py close <seat> [--pair NAME] --negative --why "<why this family is done>"
  f1s_yinyang.py status [<seat>]
  f1s_yinyang.py queue <seat> [--pair NAME] --goal ... --verify ... --metric ...   (next goal; opens by itself)
  f1s_yinyang.py tick  [<seat>] [--cwd DIR] --commit <sha>                         (git_smart runs it after each commit)
  f1s_yinyang.py tick  <seat> --open-next                                          (queue starts it when no pair is in progress)
  f1s_yinyang.py tick  <seat> --event <name>                                       (a rider after a data refresh: receipts that
                                                                                   change with no commit; unchanged metric = no round)

Self-driving (operator 2026-11-22 「不是應該你的架構自己推進?」): until then nothing called round, so every pair moved
only when the operator pasted the next step.  Now git_smart.exe starts `tick` after each commit: yin judges the
committing seat's OPEN/REJECT pairs on that commit, and once none is in progress the next queued goal opens and is
ordered to the seat (an order file its main chat loads).  A next step goes into `queue`, never into a suggestion for the operator.

Named pairs (2026-11-22): a seat holds one pair per NAME (default "main"), so the L1 curator's structural goal and the
yang L2's own work goal are judged side by side instead of one `open` replacing the other.  Rows without a "pair"
field belong to "main".
"""
from __future__ import annotations

import argparse
import calendar
import glob
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HUB = Path(os.environ.get("AI_WORKSPACE") or r"C:\ai_workspace")
PROJECTS = Path(os.path.expanduser(r"~\.claude\projects"))
NO_WINDOW = 0x08000000
VERIFY_TIMEOUT_S = 1800
TAIL = 600
SCALE = {"tokens": 1.0, "Mtokens": 1e6}   # R4 units: weighted tokens, or millions of them (f1s_waste status)
MIN_GAIN_REL = 0.01      # R2b default: 1% of |best|
BUDGET = 3_000_000.0     # R6 default: weighted yang tokens without an ACCEPT
IDLE_S = 48 * 3600       # R7
LIVE = ("OPEN", "REJECT", "BROKEN")


def ledger(seat: str, hub: Path | None = None) -> Path:
    return (hub or HUB) / seat / "runtime" / "f1s-yinyang.jsonl"


def rows(seat: str, hub: Path | None = None) -> list[dict]:
    p = ledger(seat, hub)
    if not p.exists():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


VERDICT_HEAD = "YIN VERDICT (f1s_yinyang tick judged these commits; nobody needs to send or ask for them by session message):"
VERDICT_WINDOW_S = 24 * 3600
VERDICT_TAIL_BYTES = 64 * 1024
VERDICT_SEEN_MAX = 64


def verdict_line(seat: str, session_id: str, hub: Path | None = None, now: float | None = None) -> str:
    """The seat's new verdicts, once per conversation, for the PostToolUse audit channel (f1s_audit.step).

    Measured 2026-11-28 (2 days, every cwd): session_message wakes were the top wake cost, 69.8M weighted over 350 turns
    at ~200K each, and most were a yang chat telling its yin "round N, commit X" and the yin chat answering "ACCEPT" --
    a verdict git_smart's tick had already written here. Shown on yang's next tool step, the verdict needs no message
    and wakes nobody. Not part of the mid-turn signature on purpose: an idle conversation is not woken for it (REJECT,
    BROKEN and the next goal still go out as curator orders). Never raises; "" when there is nothing new."""
    try:
        if not seat or not session_id:
            return ""
        p = ledger(seat, hub)
        now = now or time.time()
        if not p.is_file() or now - p.stat().st_mtime > VERDICT_WINDOW_S:
            return ""
        with p.open("rb") as fh:
            fh.seek(max(0, p.stat().st_size - VERDICT_TAIL_BYTES))
            lines = fh.read().decode("utf-8", "replace").splitlines()
        seen_p = p.with_name("f1s-yinyang-seen.json")
        try:
            seen = json.loads(seen_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            seen = {}
        since = str(seen.get(session_id) or time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - VERDICT_WINDOW_S)))
        newest: dict = {}
        for ln in lines:
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("kind") == "round" and str(r.get("at_utc") or "") > since and r.get("verdict"):
                newest[r.get("pair") or "main"] = r
        if not newest:
            return ""
        top = sorted(newest.values(), key=lambda r: str(r.get("at_utc")))
        seen[session_id] = str(top[-1]["at_utc"])
        if len(seen) > VERDICT_SEEN_MAX:
            seen = dict(sorted(seen.items(), key=lambda kv: str(kv[1]))[-VERDICT_SEEN_MAX:])
        seen_p.write_text(json.dumps(seen), encoding="utf-8")
        parts = [f"{seat}/{r.get('pair') or 'main'} {r['verdict']} {str(r.get('commit'))[:9]} {str(r.get('why') or '')[:80]}"
                 for r in top[-3:]]
        return VERDICT_HEAD + " " + "; ".join(parts)
    except Exception:  # noqa: BLE001 - a hook channel must never cost a step
        return ""


def pair_names(seat: str, hub: Path | None = None) -> list[str]:
    return sorted({r.get("pair") or "main" for r in rows(seat, hub) if r.get("kind") == "open"})


def current(seat: str, hub: Path | None = None, name: str = "main") -> tuple[dict | None, list[dict]]:
    """The open pair NAME (its last 'open' row) and its rounds."""
    pair, rounds = None, []
    for r in rows(seat, hub):
        if (r.get("pair") or "main") != name:
            continue
        if r.get("kind") == "open":
            pair, rounds = r, []
        elif pair is not None and r.get("kind") == "round":
            # one commit = one verdict: a second judgement of a commit already judged (ai_ziyaoastro 11-28 row 37,
            # short sha f7160f2 after the tick's full sha) is ignored, so it can neither count for R3 nor be the state
            if r.get("verdict") != "BROKEN" and any(o.get("verdict") != "BROKEN" and same_commit(o.get("commit"), r.get("commit")) for o in rounds):
                continue
            rounds.append(r)
    return pair, rounds


def closed(seat: str, name: str = "main", hub: Path | None = None) -> dict | None:
    """The close_negative row that ended pair NAME's latest open, else None."""
    out = None
    for r in rows(seat, hub):
        if (r.get("pair") or "main") == name and r.get("kind") in ("open", "close_negative"):
            out = r if r["kind"] == "close_negative" else None
    return out


def _same_family(row: dict, goal: str, metric: str) -> bool:
    """Same metric and same goal text (whitespace and case ignored): pairs of one seat may share a metric."""
    return row.get("metric") == metric and " ".join((row.get("goal") or "").split()).lower() == " ".join(goal.split()).lower()


def _refuse_closed(seat: str, goal: str, metric: str) -> bool:
    old = next((r for r in rows(seat) if r.get("kind") == "close_negative" and _same_family(r, goal, metric)), None)
    if old:
        print(f"YIN REFUSED {seat}: this goal with this metric was closed negative as {old.get('pair')} at {old.get('at')} "
              f"({old.get('why')}); change the goal")
    return bool(old)


def _append(seat: str, row: dict, hub: Path | None = None) -> None:
    p = ledger(seat, hub)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def calib_path(hub: Path | None = None) -> Path:
    return (hub or HUB) / "_registry" / "f1s-calibration.jsonl"


def calib_record(seat: str, kind: str, self_score: float, verified_score: float, hub: Path | None = None) -> None:
    """Cook idea: one row per claim the independent verifier has measured (fail-open)."""
    try:
        p = calib_path(hub)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"seat": seat, "kind": kind, "self_score": self_score, "verified_score": verified_score,
                                 "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}) + "\n")
    except OSError:
        pass


def calibrated(seat: str, kind: str, self_score: float, n: int = 10, hub: Path | None = None) -> float:
    """self_score minus the rolling median (self - verified) gap of the last n rows for (seat, kind); no rows = unchanged."""
    try:
        gaps = []
        for ln in calib_path(hub).read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(ln)
                if r.get("seat") == seat and r.get("kind") == kind:
                    gaps.append(float(r["self_score"]) - float(r["verified_score"]))
            except (ValueError, KeyError, TypeError):
                pass
        gaps = sorted(gaps[-n:])
        if not gaps:
            return self_score
        m = len(gaps) // 2
        return self_score - (gaps[m] if len(gaps) % 2 else (gaps[m - 1] + gaps[m]) / 2)
    except OSError:
        return self_score


def run_verifier(cmd: str, cwd: Path, metric: str) -> dict:
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(cwd), shell=True, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=VERIFY_TIMEOUT_S, creationflags=NO_WINDOW if os.name == "nt" else 0)
        code, out = p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        code, out = 124, "timeout"
    m = re.findall(metric, out)
    value = None
    if m:
        try:
            value = float(str(m[-1] if not isinstance(m[-1], tuple) else m[-1][0]).replace(",", ""))
        except ValueError:
            value = None
    return {"exit": code, "value": value, "secs": round(time.time() - t0, 1), "tail": out[-TAIL:]}


# GB-5 2026-12-17: token formulas inlined from f1s_waste.py (retired; Rust owner: hub.exe usage), same numbers
_FW_WRITE_5M, _FW_WRITE_1H = 1.25, 2.0


def _fw_cache_write_cost(u: dict) -> float:
    """Weighted cache-write tokens of one usage block: 1h tier 2.0, 5m tier 1.25, tokens the tier split does not account for
    (or a transcript with no split at all) 1.25."""
    flat = int(u.get("cache_creation_input_tokens") or 0)
    tiers = u.get("cache_creation")
    if not isinstance(tiers, dict):
        return _FW_WRITE_5M * flat
    t5 = int(tiers.get("ephemeral_5m_input_tokens") or 0)
    t1 = int(tiers.get("ephemeral_1h_input_tokens") or 0)
    return _FW_WRITE_5M * t5 + _FW_WRITE_1H * t1 + _FW_WRITE_5M * max(flat - t5 - t1, 0)


def _fw_weight(u: dict) -> float:
    return ((u.get("input_tokens") or 0) + _fw_cache_write_cost(u)
            + 0.1 * (u.get("cache_read_input_tokens") or 0) + 5 * (u.get("output_tokens") or 0))

def yang_spend(since: str, session: str | None = None, projects: Path = PROJECTS) -> float | None:
    """Weighted tokens yang's own transcript spent since `since` (ISO), via f1s_waste.weight; None = no transcript."""
    session = session or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    if not session:
        return None
    files = glob.glob(str(projects / "*" / f"{session}.jsonl"))
    if not files:
        return None
    sys.path.insert(0, str(Path(__file__).parent))
    total, seen = 0.0, set()
    for ln in open(files[0], encoding="utf-8", errors="replace"):
        if '"assistant"' not in ln:
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if d.get("type") != "assistant" or str(d.get("timestamp", "")) < since:
            continue
        m = d.get("message") or {}
        if m.get("id") in seen:
            continue
        seen.add(m.get("id"))
        total += _fw_weight(m.get("usage") or {})
    return round(total)


def judge(pair: dict, rounds: list[dict], res: dict) -> tuple[str, str]:
    """Apply R1-R5 to a new verifier result; returns (verdict, why)."""
    if res["exit"] != 0 and res["value"] is None:
        verdict, why = "BROKEN", f"verifier exit {res['exit']} with no metric: fix the verifier (not counted for R3)"
    elif res["exit"] != 0:
        verdict, why = "REJECT", f"R1 verifier exit {res['exit']}"
    elif res["value"] is None:
        verdict, why = "REJECT", "R2 metric not found in verifier output"
    else:
        hist = [pair.get("baseline")] + [r["value"] for r in rounds if r.get("verdict") == "ACCEPT"]
        hist = [h for h in hist if h is not None]
        best = (max if pair.get("higher_better") else min)(hist) if hist else None
        better = best is None or (res["value"] > best if pair.get("higher_better") else res["value"] < best)
        verdict, why = ("ACCEPT", f"{best} -> {res['value']}") if better else ("REJECT", f"R2 {res['value']} not better than best {best}")
        if verdict == "ACCEPT" and best is not None:
            need = min_gain(pair, best)
            if abs(res["value"] - best) < need:
                verdict, why = "REJECT", f"R2b gain {abs(res['value'] - best):g} below min_gain {need:g} ({best} -> {res['value']})"
    judged = [r for r in rounds if r.get("verdict") != "BROKEN"]
    if verdict == "REJECT" and judged and judged[-1].get("verdict") == "REJECT":
        return "STOP", why + "; R3 second REJECT in a row"
    if verdict != "ACCEPT":
        last_acc = max((i for i, r in enumerate(rounds) if r.get("verdict") == "ACCEPT"), default=-1)
        spent = sum(r.get("spend") or 0 for r in rounds[last_acc + 1:]) + (res.get("spend") or 0)
        cap = float(BUDGET if pair.get("budget") is None else pair["budget"])
        if spent > cap:
            return "STOP", why + f"; R6 yang spent {spent:.0f} > budget {cap:.0f} with no ACCEPT"
    if pair.get("unit") in SCALE and len(rounds) + 1 >= 2 and verdict == "ACCEPT":
        saved = abs((pair.get("baseline") or 0) - res["value"]) * SCALE[pair["unit"]]
        spent = sum(r.get("spend") or 0 for r in rounds) + (res.get("spend") or 0)
        if saved < spent:
            return "STOP", why + f"; R4 saved {saved:.0f} < yang spent {spent:.0f}"
    if pair.get("unit") in SCALE and verdict == "ACCEPT":
        stop = krylov_stop(pair, rounds, res, SCALE[pair["unit"]])
        if stop:
            return "STOP", why + "; " + stop
    return verdict, why


def min_gain(pair: dict, best: float) -> float:
    """R2b threshold: the pair's own min_gain, else 1% of |best| (0 when best is 0, i.e. any gain counts)."""
    if pair.get("min_gain") is not None:
        return float(pair["min_gain"])
    return abs(best) * MIN_GAIN_REL


def krylov_stop(pair: dict, rounds: list[dict], res: dict, scale: float) -> str | None:
    """R5 (Krylov/Aitken): the last two gains g1 -> g2 shrink geometrically (kappa = g2/g1 < 1), so every future
    round together can still save at most g2*kappa/(1-kappa) = g2^2/(g1-g2) -- exactly the distance from the
    newest value to its Aitken limit (Krylov.lean geometric_tail_gain, aitken_remaining_lower).  When that whole
    tail, in tokens, is below what yang spent on this one round, no continuation can pay: STOP."""
    h = [pair.get("baseline")] + [r["value"] for r in rounds if r.get("verdict") == "ACCEPT"] + [res["value"]]
    h = [x for x in h if x is not None]
    if len(h) < 3:
        return None
    a, b, c = h[-3:]
    g1, g2 = (b - a, c - b) if pair.get("higher_better") else (a - b, b - c)
    spend = res.get("spend") or 0
    if 0 <= g2 < g1 and g2 * g2 * scale < spend * (g1 - g2):
        limit = c + (g2 * g2 / (g1 - g2) if pair.get("higher_better") else -g2 * g2 / (g1 - g2))
        return (f"R5 kappa={g2 / g1:.2f}: Aitken limit {limit:g}, the whole remaining saving "
                f"{g2 * g2 / (g1 - g2) * scale:.0f} < one round's spend {spend:.0f}")
    return None


def cmd_open(a) -> int:
    if _refuse_closed(a.seat, a.goal, a.metric) or _refuse_window(a.seat, a.verify):
        return 3
    cwd = HUB / a.seat
    res = run_verifier(a.verify, cwd, a.metric)
    row = {"kind": "open", "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "at_utc": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), "seat": a.seat, "pair": a.pair, "goal": a.goal, "verify": a.verify,
           "metric": a.metric, "higher_better": a.higher_better, "unit": a.unit, "baseline": res["value"], "baseline_exit": res["exit"],
           "paths": list(getattr(a, "paths", None) or []), "session": os.environ.get("CLAUDE_CODE_SESSION_ID") or ""}
    for k in ("min_gain", "budget"):
        if getattr(a, k, None) is not None:
            row[k] = getattr(a, k)
    _append(a.seat, row)
    print(f"YIN OPEN {a.seat}/{a.pair}: baseline={res['value']} exit={res['exit']} ({res['secs']}s) -> {ledger(a.seat)}")
    if res["value"] is None:
        print("baseline metric not found; fix --metric before the first round\n" + res["tail"])
        return 1
    return 0


def cmd_round(a, res: dict | None = None) -> int:
    pair, rounds = current(a.seat, name=a.pair)
    if pair is None:
        print(f"no open pair {a.pair!r} for {a.seat}; run open first (pairs: {pair_names(a.seat)})")
        return 2
    end = closed(a.seat, a.pair)
    if end:
        print(f"pair {a.seat}/{a.pair} is closed negative ({end.get('why')}); open a new goal")
        return 3
    if rounds and rounds[-1].get("verdict") == "STOP":
        print(f"pair {a.seat}/{a.pair} is STOPPED ({rounds[-1].get('why')}); open a new goal")
        return 3
    if not str(a.commit).startswith("event:") and any(str(r.get("commit")) == str(a.commit) or same_commit(r.get("commit"), a.commit) for r in rounds):
        # 2026-11-25 ai_trader/money_next3: commit 06dea745a was judged twice (direct round + tick), so one real
        # attempt counted as two REJECTs and R3 STOPped the pair. One commit = one verdict per pair.
        print(f"YIN SKIP {a.seat}/{a.pair}: commit {str(a.commit)[:9]} already judged for this pair")
        return 0
    if res is None and not str(a.commit).startswith("event:"):
        # 2026-11-25 ai_darkhero/rustlean: a yin chat called `round` on every yang commit and three unrelated
        # commits (Lean receipts) STOPped a 1.09M-line goal by R3. A direct round now skips a commit outside the
        # pair's scope exactly as `tick` does; git unknown commit (None) or no scope = judged as before.
        touched = commit_files(a.commit, HUB / a.seat if (HUB / a.seat).is_dir() else HUB)
        scope = pair_scope(pair)
        if touched is not None and scope and not any(_under(f, d) for f in touched for d in scope):
            print(f"YIN SKIP {a.seat}/{a.pair}: commit {str(a.commit)[:9]} touches none of {len(scope)} scope dirs, not this pair's commit")
            return 0
    env = os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    # tick path (res given): git_smart started it inside the committing chat, so env IS yang and the judge costs 0
    # (ai_ziyaoastro 11-28: yang billed to the closed opener 87d8ec73 at 0, its own +425738 booked as yin_spend)
    ticked = res is not None
    yang = (env or pair.get("session")) if ticked else (pair.get("session") or env)
    since = rounds[-1]["at_utc"] if rounds else pair["at_utc"]
    # one session's turns are billed once: the window opens at the newest round of any pair of this seat on that session
    for r in rows(a.seat):
        if r.get("kind") == "round" and yang and r.get("session") == yang and str(r.get("at_utc") or "") > since:
            since = r["at_utc"]
    res = res or run_verifier(pair["verify"], HUB / a.seat, pair["metric"])
    res["spend"] = yang_spend(since, yang or None)
    yin = yang_spend(since, env) if env and env != yang and not ticked else None
    verdict, why = judge(pair, rounds, res)
    claim = getattr(a, "claim", None)
    if claim is None and not str(a.commit).startswith("event:"):
        claim = commit_claim(a.commit, HUB / a.seat if (HUB / a.seat).is_dir() else HUB)
    if claim is not None and res["value"] is not None:
        print(f"YIN claim {claim} -> calibrated {calibrated(a.seat, 'metric', claim)} (measured {res['value']})")
        calib_record(a.seat, "metric", claim, res["value"])
    row = {"kind": "round", "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "at_utc": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
           "pair": a.pair, "commit": a.commit, "value": res["value"], "exit": res["exit"], "secs": res["secs"], "spend": res["spend"],
           "session": yang, "verdict": verdict, "why": why}
    if yin is not None:
        row["yin_spend"] = yin
    if claim is not None:
        row["claim"] = claim
    try:  # A48 blast-radius sampling: yin spot-checks red-line / top-scoring commits first (f1s_blast.py)
        import f1s_blast
        if not str(a.commit).startswith("event:"):
            row["blast"] = f1s_blast.score(a.commit, HUB / a.seat if (HUB / a.seat).is_dir() else HUB)
            if f1s_blast.flag(row["blast"], [r for r in rounds if r.get("kind") == "round"]):
                print(f"YIN SPOT-CHECK {str(a.commit)[:9]} blast={row['blast']['score']} red={row['blast']['red'][:3]}")
    except Exception:
        pass
    _append(a.seat, row)
    print(f"YIN {verdict} {a.seat}/{a.pair} round {len(rounds) + 1}: {why}; yang spent {res['spend']} weighted tokens since last round; verifier {res['secs']}s")
    if verdict != "ACCEPT":
        print(res["tail"])
    return 0 if verdict == "ACCEPT" else 1


def commit_claim(commit: str, repo: Path) -> float | None:
    """Yang's self-claimed metric from the commit message (`claim=<n>` or `claim: <n>`); None when absent."""
    try:
        p = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%B", commit], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30, stdin=subprocess.DEVNULL,
                           creationflags=NO_WINDOW if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"\bclaim\s*[=:]\s*(-?[\d,]*\.?\d+)", p.stdout or "") if p.returncode == 0 else None
    try:
        return float(m.group(1).replace(",", "")) if m else None
    except ValueError:
        return None


def idle_pairs(seat: str, hub: Path | None = None, now: float | None = None) -> list[tuple[str, float]]:
    """R7: (pair, idle hours) for OPEN/REJECT/BROKEN pairs whose last row is older than IDLE_S."""
    out = []
    for n in pair_names(seat, hub):
        if state(seat, n, hub) not in LIVE:
            continue
        pair, rounds = current(seat, hub, n)
        try:
            t = calendar.timegm(time.strptime((rounds[-1] if rounds else pair).get("at_utc") or "", "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            continue
        age = (now or time.time()) - t
        if age > IDLE_S:
            out.append((n, age / 3600))
    return out


def expire(seat: str, hub: Path | None = None, now: float | None = None) -> list[str]:
    """Write the R7 STOP row for every idle live pair; returns their names."""
    done = []
    for n, h in idle_pairs(seat, hub, now):
        st = state(seat, n, hub)
        _append(seat, {"kind": "round", "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                       "at_utc": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), "pair": n, "commit": "r7-idle",
                       "value": None, "exit": None, "secs": 0, "spend": 0, "verdict": "STOP",
                       "why": f"R7 no round for {h:.0f} h (state {st}); queue a new goal to resume"}, hub)
        print(f"YIN STOP {seat}/{n}: R7 idle {h:.0f} h")
        done.append(n)
    return done


def state(seat: str, name: str, hub: Path | None = None) -> str:
    if closed(seat, name, hub):
        return "CLOSED_NEGATIVE"
    """OPEN (no round yet), ACCEPT, REJECT or STOP: the pair's last verdict."""
    _pair, rounds = current(seat, hub, name)
    return rounds[-1]["verdict"] if rounds else "OPEN"


STALE_S = 24 * 3600   # PFKT: an OPEN graph older than 24 h is stale


def in_progress(seat: str, name: str, hub: Path | None = None, now: float | None = None) -> bool:
    """OPEN or REJECT with a row in the last 24 h; an older one no longer holds the queue back."""
    if state(seat, name, hub) not in LIVE:
        return False
    pair, rounds = current(seat, hub, name)
    last = (rounds[-1] if rounds else pair).get("at_utc") or ""
    try:
        t = calendar.timegm(time.strptime(last, "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return False
    return (now or time.time()) - t < STALE_S


def queued(seat: str, hub: Path | None = None) -> list[dict]:
    """Queued goals not opened since they were queued, oldest first."""
    out = []
    for r in rows(seat, hub):
        if r.get("kind") == "queued":
            out.append(r)
        elif r.get("kind") == "open":
            out = [q for q in out if not ((q.get("pair") or "main") == (r.get("pair") or "main") and q.get("goal") == r.get("goal"))]
        elif r.get("kind") == "close_negative":
            out = [q for q in out if not _same_family(r, q.get("goal") or "", q.get("metric"))]
        elif r.get("kind") == "queue_refused":
            out = [q for q in out if not ((q.get("pair") or "main") == (r.get("pair") or "main") and q.get("goal") == r.get("goal"))]
    return out


def cmd_close(a) -> int:
    pair, rounds = current(a.seat, name=a.pair)
    why = " ".join((a.why or "").split())
    if pair is None or not why:
        print(f"close needs an open pair and a non-empty --why (pairs of {a.seat}: {pair_names(a.seat)})")
        return 2
    if closed(a.seat, a.pair):
        print(f"pair {a.seat}/{a.pair} is already closed negative")
        return 3
    judged = [r for r in rounds if r.get("commit") != "r7-idle"]
    if judged and not any(r.get("verdict") == "REJECT" for r in judged):
        print(f"pair {a.seat}/{a.pair} has no REJECT round: close_negative only ends a family a REJECT has judged")
        return 3
    # 0 rounds (2026-11-28 ai_darkhero/sync: no commit moved PAID x in 24 h): the family was never judged, so the
    # receipt says so and the pair stops holding the queue
    last = judged[-1] if judged else {"commit": None, "value": pair.get("baseline"), "verdict": "UNJUDGED"}
    _append(a.seat, {"kind": "close_negative", "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                     "at_utc": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), "pair": a.pair, "goal": pair.get("goal"),
                     "metric": pair.get("metric"), "commit": last.get("commit"), "value": last.get("value"),
                     "verdict": last.get("verdict"), "baseline": pair.get("baseline"), "rounds": len(judged), "why": why,
                     "session": os.environ.get("CLAUDE_CODE_SESSION_ID") or ""})
    print(f"YIN CLOSED_NEGATIVE {a.seat}/{a.pair}: last round {str(last.get('commit'))[:9]} value={last.get('value')} "
          f"{last.get('verdict')}")
    if queued(a.seat) and not any(in_progress(a.seat, n) for n in pair_names(a.seat)):
        _kick(a.seat)
    return 0


# A verifier that reads a time-window measurement (spend per day, waste since, io per cwd) moves with the clock and
# other cwds' traffic, not with this seat's commit, so a commit-judged pair on it ACCEPTs or REJECTs noise.
WINDOW_METRIC = re.compile(r"(?<!test_)f1s_(?:waste|io)\.py|--since\b|--hours?\b|--days?\b|--window\b", re.IGNORECASE)


def _refuse_window(seat: str, verify: str) -> bool:
    hit = WINDOW_METRIC.search(verify or "")
    if hit:
        print(f"YIN REFUSED {seat}: the verifier reads a time-window measurement ({hit.group(0)}), which no single "
              "commit moves; queue a test or file count the commit changes (e.g. a pytest passed count)")
    return bool(hit)


def cmd_queue(a) -> int:
    if _refuse_closed(a.seat, a.goal, a.metric) or _refuse_window(a.seat, a.verify):
        return 3
    row = {"kind": "queued", "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "seat": a.seat, "pair": a.pair, "goal": a.goal,
           "verify": a.verify, "metric": a.metric, "higher_better": a.higher_better, "unit": a.unit,
           "paths": list(getattr(a, "paths", None) or [])}
    for k in ("min_gain", "budget"):
        if getattr(a, k, None) is not None:
            row[k] = getattr(a, k)
    _append(a.seat, row)
    print(f"YIN QUEUED {a.seat}/{a.pair} ({len(queued(a.seat))} waiting): opens by itself once no pair of {a.seat} is OPEN or REJECT")
    if not any(in_progress(a.seat, n) for n in pair_names(a.seat)):
        _kick(a.seat)   # ai_trader 11-25: a goal queued after the last tick waited for the next commit
    return 0


def _kick(seat: str) -> None:
    """No pair in progress: start `tick <seat> --open-next` detached so the queued goal opens (verifier baseline) and
    is ordered to yang now, without blocking the queue caller. Console python + CREATE_NO_WINDOW like git_smart.
    The caller is usually yin, so its session id is not passed on: the opened pair must not bill yin's chat as yang."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_SESSION_ID"}
    try:
        subprocess.Popen([sys.executable.replace("pythonw.exe", "python.exe"), str(Path(__file__).resolve()), "tick", seat,
                          "--open-next"], cwd=str(HUB), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=NO_WINDOW if os.name == "nt" else 0)
        print(f"YIN QUEUED {seat}: no pair in progress, open-next tick started")
    except OSError as exc:
        print(f"YIN QUEUED {seat}: open-next tick not started ({exc}); the next commit opens it")


def _issue(seat: str, mod, pair: str, title: str, text: str):
    """Order yang through curator_orders; a failure is printed AND written to the ledger (tick runs with stdout
    discarded, so a print alone hid why ai_trader/rust opened at 11-25 13:27:29 with no order)."""
    try:
        mod = mod or _seat_of(str(HUB / seat))[1]
        o = mod.issue(seat, title, text, cwd=str(HUB / mod.curator()), machine={"source": "f1s_yinyang.tick", "pair": pair})
        print(f"tick {seat}/{pair}: order #{o.get('n')}")
        return o.get("n")
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"[:300]
        print(f"tick {seat}/{pair}: order not issued: {err}")
        _append(seat, {"kind": "order_failed", "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "pair": pair, "title": title[:120], "error": err})
        return None


def _reject_text(seat: str, pair: str, commit: str, why: str) -> str:
    return (f"Yin-yang pair {seat}/{pair}: commit {commit[:10]} was judged REJECT ({why}).\n"
            "The next round is yours: fix it and commit through git_smart.exe (the tick re-judges). A second REJECT in a "
            "row STOPs the pair (R3); if the goal is wrong, queue a better one with `f1s_yinyang.py queue`.")


def same_commit(a: str | None, b: str | None) -> bool:
    """One commit, full or abbreviated sha (ai_trader 11-25: git_smart ticked 9eba5a518f3b..., ship_dev.py ticked
    9eba5a518, and rust was judged twice on one research commit, REJECT then STOP by wall-time noise)."""
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    if a and a == b:
        return True
    if not a or not b or a.startswith("event:") or b.startswith("event:"):
        return a == b and bool(a)
    return min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))


def commit_files(commit: str, repo: Path) -> list[str] | None:
    """Absolute normcased paths the commit changed, or None when git cannot say (then every pair is judged)."""
    def git(*args):
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=30, stdin=subprocess.DEVNULL,
                           creationflags=NO_WINDOW if os.name == "nt" else 0)
        return p.stdout if p.returncode == 0 else None
    try:
        top, names = git("rev-parse", "--show-toplevel"), git("show", "--name-only", "--format=", commit)
    except (OSError, subprocess.SubprocessError):
        return None
    if not top or names is None:
        return None
    return [os.path.normcase(os.path.abspath(os.path.join(top.strip(), n))) for n in names.splitlines() if n.strip()]


def pair_scope(pair: dict) -> list[str]:
    """Directories a commit must touch to be this pair's commit: the pair's `paths`, else the folders of the existing
    non-.exe files its verify command names. Empty (verify names no file) = no gate, every commit is judged."""
    # 2026-11-25 ai_trader/0ca30d5a1: relative paths resolved against the process cwd (C:/ai_workspace), so
    # 'sinopac-trading-system/rust' missed ai_trader's own folder and the pair's commit was SKIPped. Relative entries
    # resolve against the seat dir, the folder the verifier runs in; an absolute path is unchanged by the join.
    seat = HUB / str(pair.get("seat") or "")
    base = str(seat) if pair.get("seat") and seat.is_dir() else os.getcwd()
    raw = list(pair.get("paths") or [])
    if not raw:
        for tok in re.findall(r'"([^"]+)"|(\S+)', pair.get("verify") or ""):
            t = tok[0] or tok[1]
            if not t.lower().endswith(".exe") and re.search(r"[\\/]", t) and os.path.isfile(os.path.join(base, t)):
                raw.append(os.path.dirname(os.path.join(base, t)))
    return sorted({os.path.normcase(os.path.abspath(os.path.join(base, d))) for d in raw})


_WORKTREE = re.compile(r"[\\/]\.claude[\\/]worktrees[\\/][^\\/]+(?=[\\/]|$)", re.IGNORECASE)


def _under(path: str, folder: str) -> bool:
    # 2026-11-25 ai_nuwa/q09strap: a worktree commit resolves under the main checkout while the pair's scope is the
    # worktree folder, so every one was SKIPped. Compare both by their repo-relative layout.
    path, folder = _WORKTREE.sub("", path), _WORKTREE.sub("", folder)
    return path== folder or path.startswith(folder.rstrip("\\/") + os.sep)


def _seat_of(cwd: str) -> str:
    import importlib.util
    spec = importlib.util.spec_from_file_location("f1s_yinyang_curator_orders", Path(__file__).with_name("curator_orders.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.seat_of(cwd), mod


def _grant() -> dict:
    import load_grant_client  # noqa: PLC0415
    return load_grant_client.wait_grant("f1s/yinyang", 20.0, 600.0, missing_ok=True)


def _order_text(seat: str, q: dict, baseline) -> str:
    return (f"Yin-yang pair {seat}/{q.get('pair') or 'main'} opened by itself (the previous pair closed).\n"
            f"Goal: {q['goal']}\nVerifier (yin, zero tokens): {q['verify']}\nMetric: /{q['metric']}/ "
            f"{'higher' if q.get('higher_better') else 'lower'} is better, baseline {baseline}.\n"
            "Work toward it and commit through git_smart.exe: every commit re-runs the verifier and records "
            "ACCEPT/REJECT/STOP in runtime/f1s-yinyang.jsonl without you calling round. When you see the next "
            "goal, queue it with `f1s_yinyang.py queue` instead of writing it as a suggestion.")


def _refill_text(seat: str) -> str:
    return (f"Yin-yang seat {seat} has no pair in progress and an empty queue, so yin has nothing to judge.\n"
            f"Queue its next goals from its own data: `C:/ai_workspace/_skill/engines/rust/target/deploy/hub.exe usage status --seat {seat}` "
            f"(largest waste cause) and `python C:/ai_workspace/_skill/engines/f1s_io.py` (input vs output). For each, "
            f"`f1s_yinyang.py queue {seat} --pair <name> --goal \"...\" --verify \"<test command>\" --metric \"<regex>\"`. "
            "The verifier must be a number one commit can move (a passed count, a file or row count); a time-window "
            "measurement such as f1s_waste/f1s_io itself is refused at queue time. Answer with the queued pair names, "
            "or --cannot with the reason when the seat has nothing left worth a pair.")


def _refill(seat: str, mod) -> None:
    """No pair in progress and nothing queued: ask the curator's review owner once to queue the next goals. Asked
    again only after a goal was queued or opened since (an unanswered ask is not repeated on every commit)."""
    asked = False
    for r in rows(seat):
        if r.get("kind") == "refill_asked":
            asked = True
        elif r.get("kind") in ("queued", "open"):
            asked = False
    if asked:
        return
    try:
        mod = mod or _seat_of(str(HUB / seat))[1]
        # 2026-11-28 ai_metadata: an open order (RLZ #110 round 19) is work in progress the ledger does not show
        busy = [o for o in ((getattr(mod, "load", None) or (lambda s: {}))(seat).get("orders") or [])
                # a stored order carries machine=True and the machine fields (source, pair) at top level
                if o.get("status") == "open" and o.get("source") != "f1s_yinyang.refill"]
        if busy:
            return
        cur = mod.curator()
        owner = str(getattr(mod, "reviewer", lambda: "")() or "")
        o = mod.issue(cur, f"yin-yang refill: queue the next goals of {seat}", _refill_text(seat), cwd=str(HUB / cur),
                      machine={"source": "f1s_yinyang.refill", "pair": "refill", "for_seat": seat, "session": owner})
        _append(seat, {"kind": "refill_asked", "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "order": o.get("n"), "owner": owner})
        print(f"tick {seat}: refill order #{o.get('n')} to the review owner")
    except Exception as exc:  # noqa: BLE001
        _append(seat, {"kind": "order_failed", "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "pair": "refill",
                       "title": "refill", "error": f"{type(exc).__name__}: {exc}"[:300]})


def cmd_tick(a) -> int:
    """Event-driven yin (git_smart runs it after every commit, CREATE_NO_WINDOW): judge every OPEN/REJECT pair of the
    committing seat on that commit, then open the next queued goal once none is in progress and order it to the
    seat's yang chat (f1s_live wakes an idle one). A commit that leaves a pair's verifier exit and metric unchanged
    did not work on that pair and is not a round, so unrelated commits never STOP it. A (pair, commit) already judged
    (full or short sha) is not judged again, and a commit whose diff touches none of the pair's verify folders
    (pair_scope) is skipped before the verifier runs, because a noisy wall-time metric changes on any commit."""
    seat, mod = (a.seat, None) if a.seat else _seat_of(a.cwd or os.getcwd())
    if getattr(a, "open_next", False):  # queue found no pair in progress: open the next queued goal, judge nothing
        a.event = "open-next"
    if getattr(a, "event", None):  # data event (a rider refreshed a runtime receipt, no commit): one round id per run
        a.commit = f"event:{a.event}@{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}"
    for p in HUB.glob("*/runtime/f1s-yinyang.jsonl"):   # R7 for every seat: an idle seat makes no commit of its own
        try:
            expire(p.parent.parent.name)
        except OSError:
            pass
    if not ledger(seat).exists():
        return 0
    lock = ledger(seat).with_suffix(".lock")
    try:
        if lock.exists() and time.time() - lock.stat().st_mtime < VERIFY_TIMEOUT_S + 60:
            print(f"tick {seat}: another tick holds {lock.name}")
            return 0
        lock.write_text(a.commit, encoding="utf-8")
    except OSError:
        return 0
    try:
        live =[n for n in pair_names(seat) if state(seat, n) in LIVE]
        live = [n for n in live if not any(same_commit(r.get("commit"), a.commit) for r in current(seat, name=n)[1])]
        if getattr(a, "open_next", False):
            live = []
        touched = None if a.commit.startswith("event:") else commit_files(a.commit, Path(a.cwd) if a.cwd else HUB / seat)
        q = queued(seat)
        if not live and not q:
            if not any(in_progress(seat, n) for n in pair_names(seat)):
                _refill(seat, mod)
            return 0
        grant = _grant()
        if not grant.get("ok"):
            print(f"tick {seat}: load grant refused ({grant.get('reason')}); next commit retries")
            return 0
        for n in live:
            pair, rounds = current(seat, name=n)
            scope = pair_scope(pair)
            if touched is not None and scope and not any(_under(f, d) for f in touched for d in scope):
                print(f"tick {seat}/{n}: commit {a.commit[:9]} touches none of {len(scope)} verify dirs, not this pair's commit")
                continue
            res = run_verifier(pair["verify"], HUB / seat, pair["metric"])
            prev = rounds[-1] if rounds else {"value": pair.get("baseline"), "exit": pair.get("baseline_exit")}
            if res["value"] == prev.get("value") and res["exit"] == prev.get("exit"):
                print(f"tick {seat}/{n}: unchanged ({res['value']}), not this pair's commit")
                continue
            cmd_round(argparse.Namespace(seat=seat, pair=n, commit=a.commit), res)
            last = current(seat, name=n)[1][-1]
            if last.get("verdict") == "REJECT":   # an idle yang must hear that the next round is its
                _issue(seat, mod, n, f"yin-yang {n}: REJECT {a.commit[:9]}", _reject_text(seat, n, a.commit, last.get("why") or ""))
            elif last.get("verdict") == "BROKEN":
                _issue(seat, mod, n, f"yin-yang {n}: verifier BROKEN {a.commit[:9]}",
                       f"Yin-yang pair {seat}/{n}: the verifier `{pair['verify']}` exited {last.get('exit')} and printed no "
                       f"metric /{pair['metric']}/ on commit {a.commit[:10]}. The work was not judged. Fix the verifier "
                       "(or queue the goal with a working one) and commit through git_smart.exe.")
        if any(in_progress(seat, n) for n in pair_names(seat)):
            return 0
        if not q:
            _refill(seat, mod)
            return 0
        nxt = q[0]
        ns = argparse.Namespace(seat=seat, pair=nxt.get("pair") or "main", goal=nxt["goal"], verify=nxt["verify"],
                                metric=nxt["metric"], higher_better=bool(nxt.get("higher_better")), unit=nxt.get("unit") or "",
                                paths=nxt.get("paths") or [], min_gain=nxt.get("min_gain"), budget=nxt.get("budget"))
        rc = cmd_open(ns)
        if rc == 3:   # queued before the rule (or the family closed since): drop it, the next tick opens the next one
            _append(seat, {"kind": "queue_refused", "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "pair": ns.pair, "goal": ns.goal})
            return 0
        if rc != 0:   # 2026-11-28 ai_darkhero/refill: opened with no metric and nobody was ordered
            _issue(seat, mod, ns.pair, f"yin-yang {ns.pair}: verifier BROKEN at open",
                   f"Yin-yang pair {seat}/{ns.pair} opened (goal: {nxt['goal']}) but its verifier `{ns.verify}` printed no "
                   f"metric /{ns.metric}/, so it has no baseline. Fix the verifier or close the pair with "
                   f"`f1s_yinyang.py close {seat} --pair {ns.pair} --negative --why ...` and queue it with a working one.")
            return 0
        baseline = current(seat, name=ns.pair)[0].get("baseline")
        print(f"tick {seat}: opened {ns.pair}")
        _issue(seat, mod, ns.pair, f"yin-yang {ns.pair}: {nxt['goal'][:60]}", _order_text(seat, nxt, baseline))
        return 0
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def cmd_status(a) -> int:
    seats = [a.seat] if a.seat else sorted(p.parent.parent.name for p in HUB.glob("*/runtime/f1s-yinyang.jsonl"))
    tot_yang = tot_yin = tot_dup = claims = judged = 0
    for s in seats:
        if getattr(a, "expire", False):
            expire(s)
        names = pair_names(s)
        if not names:
            print(f"{s}: no pair")
        idle = dict(idle_pairs(s))
        # rows before 2026-11-26 carry no per-round session: the same (session, spend) on a second pair of the seat
        # is the same turns billed twice, so it is shown as shared_session_dup and left out of the total
        seen: set = set()
        for n in names:
            pair, rounds = current(s, name=n)
            acc = sum(r["verdict"] == "ACCEPT" for r in rounds)
            spent = dup = 0.0
            for r in rounds:
                sess = r.get("session") or pair.get("session") or ""
                if r.get("spend") and sess and not r.get("session") and (sess, r["spend"]) in seen:
                    dup += r["spend"]
                    continue
                seen.add((sess, r.get("spend")))
                spent += r.get("spend") or 0
            yin = sum(r.get("yin_spend") or 0 for r in rounds)
            tot_yang += spent
            tot_yin += yin
            tot_dup += dup
            real = [r for r in rounds if r.get("value") is not None]
            judged += len(real)
            claims += sum(r.get("claim") is not None for r in real)
            st = state(s, n)
            last = next((r["value"] for r in reversed(rounds) if r["verdict"] == "ACCEPT"), pair.get("baseline"))
            extra = (f" shared_session_dup={dup:.0f}" if dup else "") + (f" yin_spent={yin:.0f}" if yin else "") + \
                    (f" R7-due idle={idle[n]:.0f}h" if n in idle else "")
            print(f"{s}/{n}: {st} goal={pair['goal'][:60]!r} baseline={pair.get('baseline')} now={last} rounds={len(rounds)} "
                  f"accepted={acc} yang_spent={spent:.0f}{extra}")
    print(f"TOTAL yang_spent={tot_yang:.0f} (dup removed {tot_dup:.0f}) yin_spent={tot_yin:.0f} "
          f"calibration={claims}/{judged} measured rounds carry a claim")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open"); o.add_argument("seat"); o.add_argument("--pair", default="main"); o.add_argument("--goal", required=True); o.add_argument("--verify", required=True)
    o.add_argument("--metric", required=True); o.add_argument("--higher-better", action="store_true"); o.add_argument("--unit", default="")
    o.add_argument("--paths", nargs="*", default=[], help="folders a commit must touch to count for this pair (default: the verify command's folders)")
    o.add_argument("--min-gain", type=float, help="R2b: smallest gain over the best that counts (default 1%% of |best|)")
    o.add_argument("--budget", type=float, help="R6: weighted yang tokens without an ACCEPT before STOP (default 3M)")
    r = sub.add_parser("round"); r.add_argument("seat"); r.add_argument("--pair", default="main"); r.add_argument("--commit", required=True); r.add_argument("--claim", type=float, help="yang's self-claimed metric; gap vs measured is recorded")
    c = sub.add_parser("close"); c.add_argument("seat"); c.add_argument("--pair", default="main"); c.add_argument("--why", required=True, help="why this family is done")
    c.add_argument("--negative", action="store_true", required=True, help="close with a negative-result receipt")
    s = sub.add_parser("status"); s.add_argument("seat", nargs="?"); s.add_argument("--expire", action="store_true", help="write R7 STOP rows for idle pairs")
    q = sub.add_parser("queue"); q.add_argument("seat"); q.add_argument("--pair", default="main"); q.add_argument("--goal", required=True); q.add_argument("--verify", required=True)
    q.add_argument("--metric", required=True); q.add_argument("--higher-better", action="store_true"); q.add_argument("--unit", default="")
    q.add_argument("--paths", nargs="*", default=[])
    q.add_argument("--min-gain", type=float); q.add_argument("--budget", type=float)
    t = sub.add_parser("tick"); t.add_argument("seat", nargs="?"); t.add_argument("--cwd")
    tg = t.add_mutually_exclusive_group(required=True); tg.add_argument("--commit"); tg.add_argument("--event")
    tg.add_argument("--open-next", action="store_true", help="open the next queued goal now (queue starts it)")
    a = ap.parse_args(argv)
    return {"open": cmd_open, "round": cmd_round, "status": cmd_status, "close": cmd_close, "queue": cmd_queue, "tick": cmd_tick}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
