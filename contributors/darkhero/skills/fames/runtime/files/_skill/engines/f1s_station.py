#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# token-class: ZT
"""f1s_station.py -- assembly-line stations: one bounded job, one lean headless Claude child, context kept under a cap.

operator 2026-11-07: 「自動將任務都解成多個小於50k的小視窗任務…很像是汽車流水線的概念把每個工序拆開」「直接應用在目前需要被推進
下一步的所有cwd上面並以此蒐集你的資料動態修正f1s」.

Measured 2026-11-07 (ai_nuwa, 7 real review jobs): an in-app subagent opens at 51K and peaks at 71-85K; a headless child with
six tools and no MCP opens at 11-24K and peaked at 34-47K, half the spend, same top verdict 7/7 but only 10/28 criteria --
so a station is for bounded, verifiable steps, and every run is measured here so F1S can see where it holds.

Stations (each a separate child, each with its own small context):
  inspect   read-only: what is unfinished in a cwd and which single steps would finish it, each with a verifier command
  finish    one step: edit, run the verifier, report
  verify    run a verifier command only (no model)
  triage    read-only: a seat's waiting article techniques (f1s_apply) -> covered / rejected with a reason that cites the cwd's
            files, or one bounded step with a verifier; covered/rejected close the technique, steps go to finish stations
A `pipeline` runs inspect -> finish x N -> verify for one cwd. Every child run lands in _registry/f1s-station.jsonl with calls,
peak context, spend (Opus-relative, same formula as f1s_waste), verdict. `status` is the per-cwd table f1s_control reads.
`daily` rides f1s_control.tick: the cwds with unfinished work or waiting techniques, ranked by Jev (jev_systemone, free pool;
a pool failure keeps the fallback order) when more than DAILY_CWDS want a run; each gets one triage and one pipeline a day.

    python f1s_station.py run --cwd <dir> --prompt "<job>" [--tools Read,Grep,Glob,Bash] [--model sonnet] [--effort low] [--json]
    python f1s_station.py inspect --cwd <dir>            one inspect station, prints the step list
    python f1s_station.py pipeline --cwd <dir> [--max-steps 4] [--dry]
    python f1s_station.py triage --cwd <dir> [--max 6] [--dry]       techniques of that seat, closes covered/rejected unless --dry
    python f1s_station.py daily [--dry]                               what the tick runs; --dry prints the ranked list only
    python f1s_station.py status [--days 7]
Children: --strict-mcp-config (no MCP), --disable-slash-commands, a fixed tool list, CREATE_NO_WINDOW, cwd = the seat.
Project settings load (CLAUDE.md, project hooks); user hooks do not: PROOF / F1S prompts are absent inside, the station's
verifier and this ledger stand in for them.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import REGISTRY  # noqa: E402

_FW_PROJECTS = Path.home() / ".claude" / "projects"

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


def _fw_size(u: dict) -> int:
    return (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)


def _fw_weight(u: dict) -> float:
    return ((u.get("input_tokens") or 0) + _fw_cache_write_cost(u)
            + 0.1 * (u.get("cache_read_input_tokens") or 0) + 5 * (u.get("output_tokens") or 0))


LEDGER = Path(REGISTRY) / "f1s-station.jsonl"
STATE = Path(REGISTRY) / "f1s-station.json"
HUB = Path(REGISTRY).parent
DAILY_CWDS = 4
DAILY_S = 20 * 3600
MAX_STEPS = 2
CAP = 50_000                 # the operator's station size
READ_TOOLS = "Read,Grep,Glob,Bash"
EDIT_TOOLS = "Read,Grep,Glob,Bash,Edit,Write"
# headless -p runs answer every permission prompt with a denial, so the shell commands a station may need are allowed up front
READ_ALLOW = "Bash(git status*),Bash(git diff*),Bash(git log*),Bash(git show*),Bash(ls*),Bash(dir*),Bash(cat *),Bash(head *),Bash(wc *),Bash(python C:/ai_workspace/_skill/engines/f1s_squeeze.py*)"
EDIT_ALLOW = READ_ALLOW + ",Bash(python *),Bash(python3 *),Bash(cd *),Bash(py *),Bash(node *),Bash(npm test*),Bash(npm run*),Bash(pytest*)"
MODEL = "sonnet"
# a station is a bounded job with a clear brief, so its child runs at low effort (claude -p --effort). 2026-11-13 A/B, same INSPECT
# prompt on ai_career (ledger sessions b640bc80 high / 8486b801 low): calls 3/3, peak 14212/14212, spend 17479 -> 6867 (-61%),
# cost $0.0498 -> $0.0148, same verdict. Pass effort="high" only when a station answer is judged too shallow.
EFFORT = "low"
TIMEOUT = 900
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GUARD = ("Rules: stay inside this directory; never read or touch any .env, .pfx, env/ or _secrets; never git commit, push, "
         "stash, reset or switch branches; write only the files the step names; no new .md or .json unless the step says so; "
         "run shell commands one at a time as plain commands (a compound command with |, ;, && or a redirect is denied here); "
         "for verbose git diff/log, or grep output run it as `python C:/ai_workspace/_skill/engines/f1s_squeeze.py -- <cmd>` "
         "(it keeps every changed or failing line and counts what it dropped); "
         "answer in Traditional Chinese, conclusion first.")


def _cli() -> str:
    import shutil
    found = shutil.which("claude")
    if found:
        return found
    for cand in (r"%APPDATA%\npm\claude.cmd", r"%LOCALAPPDATA%\Programs\claude\claude.exe"):
        p = os.path.expandvars(cand)
        if os.path.isfile(p):
            return p
    raise FileNotFoundError("claude CLI not on PATH")


def _transcript(session_id: str) -> str | None:
    hits = glob.glob(str(_FW_PROJECTS / "*" / f"{session_id}.jsonl"))
    return hits[0] if hits else None


def _calls(path: str) -> tuple[int, int, float]:
    """(calls, peak context, spend) from the child's own transcript, deduped by message id."""
    seen, n, peak, spend = set(), 0, 0, 0.0
    with open(path, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            m = d.get("message") or {}
            u, mid = m.get("usage"), m.get("id")
            if not u or not mid or mid in seen:
                continue
            seen.add(mid)
            n += 1
            peak = max(peak, _fw_size(u))
            spend += _fw_weight(u)
    return n, peak, spend


def _weight(u: dict) -> float:
    return ((u.get("input_tokens") or 0) + _fw_cache_write_cost(u)
            + 0.1 * (u.get("cache_read_input_tokens") or 0) + 5 * (u.get("output_tokens") or 0))


def run(cwd: str, prompt: str, *, tools: str = READ_TOOLS, model: str = MODEL, station: str = "run", timeout: float = TIMEOUT,
        verifier: str | None = None, settings: str = "project", allow: str | None = None, effort: str = EFFORT,
        env_extra: dict | None = None, may_edit: list | None = None) -> dict:
    """One station: spawn the lean child, wait, measure, append to the ledger. Returns the ledger row (+ `text`).
    env_extra: variables set on THIS child only (A/B of a CLI experiment such as CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1);
    never os.environ or settings.json. The ledger records the keys so on/off runs compare by `env`."""
    allow = allow or (EDIT_ALLOW if "Edit" in tools else READ_ALLOW)
    argv = [_cli(), "-p", "--output-format", "json", "--model", model, "--effort", effort, "--strict-mcp-config", "--disable-slash-commands",
            "--tools", tools, "--setting-sources", settings, "--permission-mode", "acceptEdits", "--allowedTools", allow]
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
    env["F1S_STATION"] = station
    env.update({str(k): str(v) for k, v in (env_extra or {}).items()})
    locked = _verifier_files(cwd, verifier, may_edit) if verifier else {}
    t0 = time.time()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env,
                                text=True, encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW)
        out, err = proc.communicate(input=prompt + "\n\n" + GUARD, timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err, rc = "", "timeout", -1
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "t": time.time(), "cwd": os.path.basename(os.path.abspath(cwd)), "station": station,
           "model": model, "effort": effort, "tools": tools, "rc": rc, "secs": int(time.time() - t0), "prompt_chars": len(prompt)}
    if env_extra:
        row["env"] = sorted(env_extra)
    text, doc = "", {}
    try:
        doc = json.loads(out) if out.strip().startswith("{") else {}
        text = doc.get("result") or ""
    except ValueError:
        text = out
    row.update(session=doc.get("session_id"), turns=doc.get("num_turns"), cost_usd=doc.get("total_cost_usd"), error=bool(doc.get("is_error")) or rc != 0,
               denied=[d.get("tool_input", {}).get("command") or d.get("tool_name") for d in (doc.get("permission_denials") or [])][:5])
    path = _transcript(doc.get("session_id") or "")
    if path:
        row["calls"], row["peak"], row["spend"] = _calls(path)
    else:
        u = doc.get("usage") or {}
        row["calls"], row["peak"], row["spend"] = None, _fw_size(u) if u else None, _weight(u) if u else None
    row["under_cap"] = bool(row["peak"] and row["peak"] <= CAP)
    served = doc.get("modelUsage")
    if isinstance(served, dict) and served:   # article row f39edf6e1f: the model that answered, not only the one asked for
        row["served"] = sorted(served)
    if doc.get("stop_reason"):
        row["stop_reason"] = doc.get("stop_reason")
    if verifier:
        row["verifier"], row["verified"] = verifier, verify(cwd, verifier)
        changed = sorted(f for f, h in locked.items() if _sha(os.path.join(cwd, f)) != h)
        if changed:   # article rows 96e74c30ce / 9558737de5: a child that edits its own acceptance test has not passed it
            row["verifier_tampered"], row["verified"] = changed, False
    if row["error"]:
        row["stderr"] = (err or "")[-300:]
        row["why"] = str(text or "")[:200]   # the CLI's own words (2026-12-04: a logged-out CLI looked like 22 order failures)
    with open(LEDGER, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {**row, "text": text}


def _sha(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""


def _verifier_files(cwd: str, command: str, may_edit: list | None = None) -> dict:
    """The files a verifier command names that already exist, with their hash before the child runs. The child may
    change the code under test, never the test that judges it; files the step itself lists (may_edit) are its to edit,
    and a test that does not exist yet is the child's to write."""
    free = {os.path.normcase(os.path.normpath(str(f))) for f in (may_edit or [])}
    out = {}
    for tok in re.split(r"[\s\"']+", command or ""):
        tok = tok.split("::")[0]
        if not tok or tok.startswith("-") or os.path.normcase(os.path.normpath(tok)) in free:
            continue
        full = os.path.join(cwd, tok)
        if os.path.isfile(full):
            out[tok] = _sha(full)
    return out


def verify(cwd: str, command: str, timeout: float = 300) -> bool:
    """The station's own judge: a shell command whose exit code decides. No model."""
    try:
        proc = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout, creationflags=CREATE_NO_WINDOW)
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


INSPECT = """You are the INSPECT station of an assembly line for this repository. Read only; change nothing.
1. `git status --porcelain` and `git diff --stat` (and `git diff` of the small files) to see what is unfinished.
2. Decide for each unfinished piece whether it is (a) already complete and only uncommitted, (b) a started change that one bounded
   step could finish, or (c) data/artifact churn that no step should touch (deleted media, registry state, generated files).
3. Answer with ONE json object inside a ```json fence and nothing after it:
{"summary": "<two sentences, Traditional Chinese>",
 "steps": [{"id": "s1", "files": ["<path>"], "do": "<one bounded step, imperative, specific>",
            "verifier": "<shell command that exits 0 when the step is done, e.g. python -m pytest tests/test_x.py -q or python -m py_compile x.py>",
            "why": "<what in the diff says it is unfinished>"}],
 "skip": ["<path or pattern>: <why no step>"]}
Only list a step when the diff itself shows an unfinished change and a command can verify it; an empty steps list is a fine answer."""

FINISH = """You are a FINISH station of an assembly line for this repository. One step only.
Step: {do}
Files: {files}
Why it is unfinished: {why}
Verifier (must exit 0 when you are done; run it yourself): {verifier}
Do the step, run the verifier, then answer in two sentences: what changed and the verifier's exit code."""


def _json_block(text: str) -> dict:
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.S) or re.search(r"(\{.*\})", text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except ValueError:
        return {}


def inspect(cwd: str, model: str = MODEL) -> dict:
    row = run(cwd, INSPECT, tools=READ_TOOLS, model=model, station="inspect")
    plan = _json_block(row.get("text") or "")
    return {**row, "plan": plan}


def pipeline(cwd: str, max_steps: int = 4, dry: bool = False, model: str = MODEL) -> dict:
    ins = inspect(cwd, model)
    steps = (ins.get("plan") or {}).get("steps") or []
    out = {"cwd": os.path.basename(os.path.abspath(cwd)), "inspect": {k: ins.get(k) for k in ("calls", "peak", "spend", "secs", "error")},
           "summary": (ins.get("plan") or {}).get("summary"), "steps": [], "skip": (ins.get("plan") or {}).get("skip") or []}
    for s in steps[:max_steps]:
        if not s.get("verifier") or not s.get("do"):
            out["steps"].append({"id": s.get("id"), "status": "no_verifier"})
            continue
        if dry:
            out["steps"].append({**s, "status": "dry"})
            continue
        prompt = FINISH.format(do=s["do"], files=", ".join(s.get("files") or []), why=s.get("why") or "", verifier=s["verifier"])
        r = run(cwd, prompt, tools=EDIT_TOOLS, model=model, station="finish", verifier=s["verifier"], may_edit=s.get("files"))
        out["steps"].append({**s, "status": "verified" if r.get("verified") else "failed", "calls": r.get("calls"), "peak": r.get("peak"),
                             "spend": r.get("spend"), "secs": r.get("secs"), "answer": (r.get("text") or "")[:300]})
    return out


TRIAGE = """You are the TRIAGE station of an assembly line for this repository (seat {seat}). Read only; change nothing.
Below are techniques harvested from articles and routed to this seat. For each one, read what this repository already has
(skills, scripts, engines, docs) and decide:
  covered  - the repository already does this; cite the file that shows it
  rejected - it does not apply to this seat's work, or it is a habit for the conversation rather than something a file can hold;
             say why in one sentence
  step     - one bounded change to a named file would apply it AND a shell command can verify it (a test, py_compile, a probe)
Answer with ONE json object inside a ```json fence and nothing after it:
{{"techniques": [{{"id": "<id>", "fate": "covered|rejected|step", "evidence": "<repo-relative file path, for covered>",
                   "note": "<one sentence>", "step": {{"files": ["<path>"], "do": "<bounded change>", "verifier": "<shell command exiting 0 when done>"}}}}]}}
Techniques:
{items}"""


def _apply():
    import f1s_apply
    return f1s_apply


def triage(cwd: str, max_items: int = 6, dry: bool = False, model: str = MODEL) -> dict:
    """One child reads the seat's waiting techniques against the cwd; covered/rejected are closed, steps are returned."""
    seat = os.path.basename(os.path.abspath(cwd))
    fa = _apply()
    rows_ = [r for r in fa.listing(seat=seat, state="new", top=50) if r.get("effort") in ("small", "medium")][:max_items]
    if not rows_:
        return {"cwd": seat, "techniques": 0, "closed": [], "steps": []}
    items = "\n".join(f"- id {r['id']}: {r['what']} (article's test: {r.get('test') or '-'})" for r in rows_)
    row = run(cwd, TRIAGE.format(seat=seat, items=items), tools=READ_TOOLS, model=model, station="triage")
    answers = {a.get("id"): a for a in (_json_block(row.get("text") or "").get("techniques") or []) if isinstance(a, dict)}
    out = {"cwd": seat, "techniques": len(rows_), "closed": [], "steps": [], "unanswered": [], "dry": dry,
           "station": {k: row.get(k) for k in ("calls", "peak", "spend", "secs", "error")}}
    for r in rows_:
        a = answers.get(r["id"])
        if not a or a.get("fate") not in ("covered", "rejected", "step"):
            out["unanswered"].append(r["id"])
            continue
        if a["fate"] == "step" and (a.get("step") or {}).get("verifier"):
            out["steps"].append({"id": r["id"], **a["step"], "why": a.get("note") or r["what"]})
            continue
        if a["fate"] == "step":
            a = {**a, "fate": "rejected", "note": "step without a verifier: " + str(a.get("note") or "")}
        evidence = os.path.join(cwd, a.get("evidence") or "") if a.get("evidence") else ""
        if a["fate"] == "covered" and not os.path.exists(evidence):
            out["unanswered"].append(r["id"])      # a `covered` whose cited file is not there is not a close
            continue
        note = "station triage: " + str(a.get("note") or "")[:300]
        if not dry:
            try:
                fa.close(r["id"], a["fate"], evidence=evidence, note=note, seat="ai_darkhero")
            except ValueError as exc:
                out["unanswered"].append(f"{r['id']}: {exc}")
                continue
        out["closed"].append({"id": r["id"], "fate": a["fate"], "note": note[:120], "evidence": evidence})
    return out


def finish_steps(cwd: str, steps: list[dict], model: str = MODEL) -> list[dict]:
    out = []
    for s in steps:
        prompt = FINISH.format(do=s["do"], files=", ".join(s.get("files") or []), why=s.get("why") or "", verifier=s["verifier"])
        r = run(cwd, prompt, tools=EDIT_TOOLS, model=model, station="finish", verifier=s["verifier"], may_edit=s.get("files"))
        out.append({**s, "status": "verified" if r.get("verified") else "failed", "calls": r.get("calls"), "peak": r.get("peak"),
                    "spend": r.get("spend"), "secs": r.get("secs"), "answer": (r.get("text") or "")[:300]})
    return out


ORDER = """You are the ORDER station of an assembly line for this repository (seat {seat}). A curator order arrived while the
seat's own conversation was too large to wake for it; you do the order instead, from the order text alone.
Order #{n} {title}:
{do}
The order may tell you to report with `curator_orders.py answer` or `claim`: do NOT run either, the station reports for you.
Do the order, verify what you changed, then end with ONE json object inside a ```json fence and nothing after it:
{{"status": "done" or "cannot", "evidence": ["<path, relative to this directory, of an existing file you changed for this order>"],
 "note": "<two sentences, Traditional Chinese: counts before/after, what is left>"}}
Answer "cannot" (empty evidence, the reason in note) when the order needs the conversation's own history, a decision, a
credential or anything these rules forbid; never claim done without a file you changed.
Steps that open or tick a yin-yang pair, commit or push are not yours: skip them (the hub's sweeper commits tracked
changes; measure before and after and run the tests yourself, numbers in note). Such a step is never a reason to answer "cannot".
Move a file with plain `mv` inside this directory (`mkdir -p` first, as its own command): `git mv` is not allowed to a
station, and the sweeper records the rename. Moving into _delete never needs git.
Article techniques ([id] rows): do NOT run `f1s_apply.py close` (it writes outside this directory); add one entry per
technique to the same object and the station closes them for you:
"techniques": [{{"id": "<id>", "fate": "applied|covered|rejected|nouse", "evidence": "<applied/covered: an existing path
relative to this directory, a hub path such as _skill/engines/x.py, or a commit sha>", "note": "<why, one sentence>"}}]
rejected and nouse need the note; applied and covered need the evidence. A fate for every technique is the order done."""
TECH_ID = re.compile(r"\[([0-9a-f]{10})\]")


def close_techniques(seat: str, proposed, order_text: str, fa=None) -> dict:
    """The fates a station proposed, closed from the hub (2026-11-19: four stations gave back ai_demo#24, ai_network#30,
    ai_ut#22, ai_wallpaper#6 with 0 closed, because `f1s_apply.py close` writes outside their cwd). f1s_apply.close keeps
    its own checks (owner seat, evidence that exists, a note for rejected). `left` = the order's technique ids still open."""
    fa = fa or _apply()
    out: dict = {"closed": [], "refused": []}
    for t in proposed if isinstance(proposed, list) else []:
        if not isinstance(t, dict) or not t.get("id") or t.get("fate") not in ("applied", "covered", "rejected", "nouse"):
            continue
        evidence = str(t.get("evidence") or "").strip()
        evidence = evidence[len("commit:"):] if evidence.startswith("commit:") else evidence
        try:
            fa.close(str(t["id"]), t["fate"], evidence=evidence, note="[lean station] " + str(t.get("note") or "")[:280], seat=seat)
            out["closed"].append(f"{t['id']}:{t['fate']}")
        except ValueError as exc:
            out["refused"].append(f"{t['id']}: {str(exc)[:120]}")
    rows = fa.load()["techniques"]
    named = [i for i in dict.fromkeys(TECH_ID.findall(order_text or "")) if i in rows]
    out["left"] = [i for i in named if rows[i].get("seat") == seat and rows[i].get("status") in ("new", "ordered")]
    out["named"] = len(named)
    return out
ORDER_CONFIRM_S = 1.0


def _record_failure(co, seat: str, n: int, why: str) -> None:
    """Why a station gave an order back, kept on the order itself (`station_failures`: count, at, reason) through the
    curator_orders load/_save helpers; f1s_control stops handing an order after two of these. Never raises."""
    try:
        doc = co.load(seat)
        row = next(o for o in doc["orders"] if o.get("n") == n)
        old = row.get("station_failures") or {}
        row["station_failures"] = {"count": int(old.get("count") or 0) + 1, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "reason": why[:200]}
        co._save(seat, doc)
    except Exception:  # noqa: BLE001 - the release below matters more than the note
        pass


def order(seat: str, n: int, cwd: str, model: str = MODEL, sleep=time.sleep) -> dict:
    """One curator order done by a lean child instead of by the seat's large conversation (f1s_live sends it here).
    The claim is the lock: two idle chats of one seat send the same order, the later claim wins and the other exits.
    done + evidence -> answered for the seat (a routine order with fresh evidence closes mechanically); anything else
    releases the claim, so the order is back in the conversation's next prompt."""
    import curator_orders as co
    sid = f"station-{os.getpid()}-{int(time.time())}"
    try:
        co.claim(seat, n, cwd=cwd, session=sid)
    except (ValueError, PermissionError, KeyError) as exc:
        return {"seat": seat, "n": n, "skipped": str(exc)[:200]}
    sleep(ORDER_CONFIRM_S)
    row = next((o for o in co.load(seat)["orders"] if o.get("n") == n), {})
    if co.owner_of(row) != sid or row.get("status") != "open":
        return {"seat": seat, "n": n, "skipped": "claimed by another station or conversation"}
    out = {"seat": seat, "n": n, "status": "released"}
    why, never_ran = "child raised", False
    try:
        res = run(cwd, ORDER.format(seat=seat, n=n, title=row.get("title") or "", do=co.order_text(row)), tools=EDIT_TOOLS,
                  model=model, station="order")
        ans = _json_block(res.get("text") or "")
        evidence = [p for p in ans.get("evidence") or [] if isinstance(p, str) and os.path.exists(os.path.join(cwd, p))]
        out.update(peak=res.get("peak"), spend=res.get("spend"), note=str(ans.get("note") or "")[:300])
        text = co.order_text(row)
        if ans.get("techniques") and not res.get("error"):
            out["techniques"] = close_techniques(seat, ans["techniques"], text)
            if out["techniques"]["named"] and not out["techniques"]["left"] and not evidence:
                evidence = [_apply().STORE]         # every technique the order named has a fate: the ledger rows are the evidence
                ans["status"] = "done"
        if not res.get("error") and ans.get("status") == "done" and evidence:
            done = co.answer(seat, n, evidence=evidence, cwd=cwd, session=sid, note=f"[lean station] {out['note']}")
            out["status"] = done.get("status")
        else:
            # a child that errored before any model turn (no cost, no context) says nothing about the order. Measured
            # 2026-12-02..04: with the plan's weekly limit hit, 232 station runs died in 2 s at cost 0 and 22 open orders
            # reached the two-failure cap, which hands them back to the seat's large conversation.
            never_ran = bool(res.get("error")) and not res.get("cost_usd") and not res.get("peak")
            why = ("child error" if res.get("error") else f"status {ans.get('status')!r}" if ans.get("status") != "done"
                   else "no existing evidence file") + (f": {out['note']}" if out["note"] else "")
    finally:
        if out["status"] == "released":
            if never_ran:
                out["never_ran"] = True
            else:
                _record_failure(co, seat, n, why)
            try:
                co.claim(seat, n, release=True, cwd=cwd, session=sid)
            except (ValueError, PermissionError, KeyError):
                pass
    return out


CHURN = (".agents/", ".claude/", ".cursor/", "runtime/", "_registry/", ".gitignore", "AGENTS.md", "CLAUDE.md", "_work/", "out/", "feed/")


def real_wip(paths: list[str]) -> list[str]:
    """Uncommitted paths that are the seat's own work. Hub-synced skills, hook wiring, settings, runtime state and generated
    data are churn: 2026-11-07 every inspect station on four such cwds spent 14-20K to say exactly that."""
    return [p for p in paths if not any(p.replace("\\", "/").startswith(c) or ("/" + c) in p.replace("\\", "/") for c in CHURN)]


def _git_wip(cwd: Path) -> list[str]:
    try:
        proc = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=str(cwd), capture_output=True, text=True,
                              timeout=60, creationflags=CREATE_NO_WINDOW)
        return [line[3:].strip().strip('"') for line in proc.stdout.splitlines() if line[:2].strip()]
    except (OSError, subprocess.TimeoutExpired):
        return []


def candidates(hub: Path = HUB) -> list[dict]:
    """Every cwd with a reason for a run today: unfinished tracked work of its own (git, churn removed) or waiting techniques."""
    wip: dict[str, int] = {}
    try:
        doc = json.loads((Path(REGISTRY) / "session-consolidate" / "wip.json").read_text(encoding="utf-8"))
        for r in doc.get("repos") or []:
            if any(sg.get("kind") == "uncommitted" for sg in r.get("suggestions") or []):
                n = len(real_wip(_git_wip(hub / r["repo"])))
                if n:
                    wip[r["repo"]] = n
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    techs: dict[str, int] = {}
    try:
        for r in _apply().listing(state="new", top=500):
            if r.get("effort") in ("small", "medium"):
                techs[r["seat"]] = techs.get(r["seat"], 0) + 1
    except Exception:  # noqa: BLE001 - no technique ledger is not a reason to skip the wip side
        pass
    st = status()
    out = []
    for seat in sorted(set(wip) | set(techs)):
        if seat in ("ai_accountancy",) or not (hub / seat / ".git").exists():     # handed-off project; non-repos
            continue
        out.append({"cwd": seat, "wip": wip.get(seat, 0), "techniques": techs.get(seat, 0),
                    "runs": (st.get(seat) or {}).get("runs", 0), "verified": (st.get(seat) or {}).get("verified", 0)})
    return out


def rank(cands: list[dict], n: int = DAILY_CWDS) -> tuple[list[dict], str]:
    """Jev picks the order when more cwds want a run than the day allows; the free pool answers, a failure keeps the
    fallback order (fewest station runs first, then most waiting work)."""
    fallback = sorted(cands, key=lambda c: (c["runs"], -(c["wip"] + c["techniques"])))
    if len(cands) <= n:
        return fallback, "all"
    try:
        import jev_systemone as jev
        state = {"goal": "pick the cwds whose bounded steps a lean station should run today; prefer cwds with no station data yet "
                         "and the most waiting work", "cwds": cands}
        qs = {f"pick{i}": jev.question("choice", f"which cwd should run in slot {i + 1}?", [c["cwd"] for c in cands]) for i in range(n)}
        ans = jev.ask(state, qs)
        chosen, seen = [], set()
        for i in range(n):
            a = (ans.get("answers") or {}).get(f"pick{i}") or {}
            if a.get("type") == "choice" and a.get("option") and a["option"] not in seen:
                seen.add(a["option"])
                chosen.append(next(c for c in cands if c["cwd"] == a["option"]))
        if chosen:
            rest = [c for c in fallback if c["cwd"] not in seen]
            return (chosen + rest)[:n], f"jev:{ans.get('provider')}"
    except Exception as exc:  # noqa: BLE001 - advice only; the fallback order is as good a day's plan
        return fallback[:n], f"fallback:{type(exc).__name__}"
    return fallback[:n], "fallback:unanswered"


def _state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def daily(now: float | None = None, dry: bool = False, hub: Path = HUB) -> dict | None:
    """What f1s_control.tick calls once a day: triage + pipeline on the ranked cwds, result in _registry/f1s-station.json."""
    now = now or time.time()
    at = float(_state().get("at") or 0)
    if not dry and at <= now and now - at < DAILY_S:
        return None
    picked, how = rank(candidates(hub))
    doc = {"at": now, "how": how, "cwds": []}
    for c in picked:
        entry = {**c}
        if not dry:
            cwd = str(hub / c["cwd"])
            try:
                if c["techniques"]:
                    t = triage(cwd)
                    entry["triage"] = {k: t.get(k) for k in ("techniques", "closed", "unanswered", "station")}
                    entry["technique_steps"] = finish_steps(cwd, (t.get("steps") or [])[:MAX_STEPS])
                if c["wip"]:
                    entry["pipeline"] = pipeline(cwd, max_steps=MAX_STEPS)
            except Exception as exc:  # noqa: BLE001 - one cwd's failure must not stop the day's run
                entry["error"] = repr(exc)[:200]
        doc["cwds"].append(entry)
    if not dry:
        STATE.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return doc


def rows(days: float = 7) -> list[dict]:
    cut = time.time() - days * 86400
    out = []
    try:
        with open(LEDGER, encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("t", 0) >= cut:
                    out.append(d)
    except OSError:
        pass
    return out


def session_ids(days: float = 30) -> set[str]:
    """The children's transcripts sit in the cwd's project folder like main chats; measures of the cwd must leave them out."""
    return {r["session"] for r in rows(days) if r.get("session")}


def status(days: float = 7) -> dict:
    """Per cwd: runs, share under the cap, peak p50/max, spend per run, verified share. What f1s_control reads."""
    by: dict[str, list[dict]] = {}
    for r in rows(days):
        by.setdefault(r["cwd"], []).append(r)
    out = {}
    for cwd, rs in by.items():
        peaks = sorted(r["peak"] for r in rs if r.get("peak"))
        ver = [r for r in rs if "verified" in r]
        out[cwd] = {"runs": len(rs), "errors": sum(1 for r in rs if r.get("error")), "under_cap": sum(1 for r in rs if r.get("under_cap")),
                    "peak_p50": peaks[len(peaks) // 2] if peaks else 0, "peak_max": peaks[-1] if peaks else 0,
                    "spend_per_run": sum(r.get("spend") or 0 for r in rs) / len(rs), "secs_per_run": sum(r.get("secs") or 0 for r in rs) / len(rs),
                    "verified": sum(1 for r in ver if r.get("verified")), "with_verifier": len(ver),
                    "stations": sorted({r.get("station") for r in rs})}
    return out


def table(st: dict) -> list[str]:
    k = lambda v: f"{(v or 0) / 1000:5.0f}"  # noqa: E731
    lines = ["cwd              runs err <=cap peak50 peakmax spend/run secs verified"]
    for cwd, r in sorted(st.items(), key=lambda x: -x[1]["runs"]):
        lines.append(f"{cwd[:16]:16} {r['runs']:4} {r['errors']:3} {r['under_cap']:5} {k(r['peak_p50'])}K {k(r['peak_max'])}K"
                     f"  {r['spend_per_run'] / 1e6:6.3f}M {r['secs_per_run']:4.0f} {r['verified']}/{r['with_verifier']}")
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--cwd", required=True)
    r.add_argument("--prompt")
    r.add_argument("--prompt-file")
    r.add_argument("--tools", default=READ_TOOLS)
    r.add_argument("--model", default=MODEL)
    r.add_argument("--effort", default=EFFORT, choices=("low", "medium", "high", "xhigh", "max"))
    r.add_argument("--verifier")
    r.add_argument("--json", action="store_true")
    r.add_argument("--env", action="append", default=[], metavar="K=V", help="child-only env var (A/B a CLI experiment)")
    i = sub.add_parser("inspect")
    i.add_argument("--cwd", required=True)
    i.add_argument("--model", default=MODEL)
    p = sub.add_parser("pipeline")
    p.add_argument("--cwd", required=True)
    p.add_argument("--max-steps", type=int, default=4)
    p.add_argument("--dry", action="store_true")
    p.add_argument("--model", default=MODEL)
    t = sub.add_parser("triage")
    t.add_argument("--cwd", required=True)
    t.add_argument("--max", type=int, default=6)
    t.add_argument("--dry", action="store_true")
    o = sub.add_parser("order")
    o.add_argument("--seat", required=True)
    o.add_argument("--cwd", required=True)
    o.add_argument("--n", type=int, required=True)
    o.add_argument("--model", default=MODEL)
    d = sub.add_parser("daily")
    d.add_argument("--dry", action="store_true")
    s = sub.add_parser("status")
    s.add_argument("--days", type=float, default=7)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        prompt = a.prompt or Path(a.prompt_file).read_text(encoding="utf-8")
        row = run(a.cwd, prompt, tools=a.tools, model=a.model, verifier=a.verifier, effort=a.effort,
                  env_extra=dict(e.split("=", 1) for e in a.env if "=" in e) or None)
        print(json.dumps(row, ensure_ascii=False, indent=1) if a.json else row["text"])
        print(f"[station calls={row.get('calls')} peak={row.get('peak')} spend={row.get('spend')} under_cap={row.get('under_cap')}]", file=sys.stderr)
    elif a.cmd == "inspect":
        print(json.dumps({k: v for k, v in inspect(a.cwd, a.model).items() if k != "text"}, ensure_ascii=False, indent=1))
    elif a.cmd == "pipeline":
        print(json.dumps(pipeline(a.cwd, a.max_steps, a.dry, a.model), ensure_ascii=False, indent=1))
    elif a.cmd == "triage":
        print(json.dumps(triage(a.cwd, a.max, a.dry), ensure_ascii=False, indent=1))
    elif a.cmd == "order":
        print(json.dumps(order(a.seat, a.n, a.cwd, a.model), ensure_ascii=False, indent=1))
    elif a.cmd == "daily":
        print(json.dumps(daily(dry=a.dry) or {"skipped": "inside the daily gap"}, ensure_ascii=False, indent=1))
    else:
        print("\n".join(table(status(a.days))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
