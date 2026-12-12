#!/usr/bin/env python3
"""curator_orders.py — F1S governs every cwd: ai_darkhero's correction orders outrank a seat's own decisions.

operator 2026-10-24: 「你來想一個好辦法解決 ai_darkhero 的對話擁有最高權限來校正除了你以外的cwd內容」, then
「優先於 然後馬上實作疊代f1s (f1s就是會優先於其他cwd的意思 你構造f1s 用f1s統御其他cwd)」. T1 `f1s-governs` states
the precedence; red lines and the operator's own words in a seat stay above an order.

An order lives in _registry/curator-orders/<seat>.json and reaches the seat four ways:
  1. claude_session_hook.py puts the seat's open orders first in every SessionStart / UserPromptSubmit context,
  2. claude-run-until-done-hook.py keeps the seat's turn going while an order is open (its existing caps apply),
  3. git_smart.py refuses a non-curator commit that touches a path an order froze,
  4. fleet-process-guard.py stops a process whose command line an order forbids (never the protected list).
The seat answers with evidence paths or a reason; the curator closes the order (its freeze/forbid end) or reopens it.

operator 2026-10-29 (「讓f1s直接把這裡討論的內容變成完整提示詞直接送到其他對應cwd的主對話直接開始」): the `do` text IS the
complete prompt the seat executes -- self-contained (goal, context, concrete steps, constraints, acceptance, how to
answer), never a pointer into ai_darkhero's conversation. Delivery to the seat's MAIN conversation: f1s_live wakes an
idle chat with the full text; when the curator sends it itself (desktop send_message, or start_session in that cwd
when no chat is open) it records `deliver <seat> <n> --session <id>` so the order knows which conversation runs it.

CLI (issue / reopen / close only from the curator's cwd, ai_darkhero or the hub root):
  python curator_orders.py issue <seat> --title T (--do TEXT | --prompt-file PATH) [--freeze HUB_PATH]... [--forbid CMDLINE_PART]...
  python curator_orders.py deliver <seat> <n> --session LOCAL_ID   (the seat's main conversation it was sent to)
  python curator_orders.py list [<seat>]
  python curator_orders.py answer <seat> <n> --evidence PATH [PATH...] [--note "dead 15 -> 3; commit abc1234"] | --cannot REASON
  python curator_orders.py claim <seat> <n> [--release] [--session ID]   (owner: the one conversation pushed to answer)
  python curator_orders.py reopen <seat> <n> --note TEXT
  python curator_orders.py close <seat> <n>
The cwd check keeps a seat from issuing or closing by accident; it is not a sandbox.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _projects  # noqa: E402
from _paths import COMMON as HUB, REGISTRY  # noqa: E402

ORDERS_DIR = os.path.join(REGISTRY, "curator-orders")
CONTROL_STATE = os.path.join(REGISTRY, "f1s-control.json")
SESSION_SCOPE = os.path.join(REGISTRY, "f1s-session-scope.json")  # {"sessions": {<id>: <the one thing it does>}}
TECHNIQUES = os.path.join(REGISTRY, "f1s-apply.json")
UNCLAIMED_AFTER_S = 3600
NUDGE_MAX = 4                                       # nudge_unclaimed wakes per order, doubling gap
STALE_OWNER_AFTER_S = 3600  # owner transcript silent this long (= cache TTL): wake the seat (operator 11-27 「不要像白癡一樣停下來」; was 6 h)
HANDOVER_AFTER_S = 3600  # owner transcript silent this long (the cache TTL): a same-seat chat holding evidence may answer
CLAUDE_PROJECTS = os.path.join(os.path.expanduser("~"), ".claude", "projects")
CURATOR_FALLBACK = "ai_darkhero"
REVIEW_SAMPLE = 8       # one routine order in this many still gets the curator's review
REVIEW_BATCH = 8        # answers with fresh evidence that wake an idle curator chat together (wake_queue)
REVIEW_BATCH_H = 6.0    # ... or the oldest of them waiting this many hours
MECHANICAL = "mechanical"
ACTIVE = ("open", "done", "cannot")  # freeze / forbid hold until the curator closes the order
PROTECTED = ("logioptionsplus", "optionsplusupdater")  # T1 protect-logi-options-plus: never a forbid target
MIN_FORBID_CHARS = 8  # "python" would stop half the box


def seat_of(cwd: str) -> str:
    """Registered seat owning `cwd` (nearest registered ancestor; hub root and hub infra -> curator).

    A seat worktree `_worktrees/<seat>-<suffix>` belongs to <seat>, not to the hub it sits in: ai_trader-dev resolved to
    the curator, so git_smart's yin tick never ran rounds for ai_trader's pairs (rust at rounds=0 over 5 commits, 11-25)
    and that worktree passed _require_curator."""
    node = os.path.abspath(cwd or os.getcwd())
    worktree = _worktree_seat(node)
    if worktree:
        return worktree
    while True:
        try:
            name, meta = _projects.whoami(node)
        except Exception:
            name, meta = "unknown", None
        if meta:
            return str(name)
        parent = os.path.dirname(node)
        if parent == node:
            return "unknown"
        node = parent


def _worktree_seat(path: str) -> str:
    """<seat> for a path under HUB/_worktrees/<seat>-<suffix> whose <seat> is a registered seat folder, else ''."""
    root = os.path.normcase(os.path.join(os.path.abspath(HUB), "_worktrees"))
    rel = os.path.relpath(os.path.normcase(path), root) if os.path.normcase(path).startswith(root + os.sep) else ""
    head = rel.split(os.sep, 1)[0] if rel else ""
    while "-" in head:
        head = head.rsplit("-", 1)[0]
        try:
            name, meta = _projects.whoami(os.path.join(HUB, head))
        except Exception:
            name, meta = "unknown", None
        if meta and os.path.normcase(str(name)) == head:
            return str(name)
    return ""


def curator() -> str:
    seat = seat_of(HUB)
    return seat if seat != "unknown" else CURATOR_FALLBACK


def is_curator(cwd: str) -> bool:
    return seat_of(cwd) == curator()


def _session_cwd() -> str | None:
    """Folder of the Claude Code session running this command (nearest claude-code ancestor), or None.

    The cwd alone can be faked by `cd C:\\ai_workspace`: on 2026-10-28 a jci_taipei session closed its own orders
    #4 and #5 that way, minutes after answering them, before the curator had reviewed either."""
    try:
        import psutil  # noqa: WPS433
        for proc in psutil.Process(os.getpid()).parents():
            try:
                if proc.name().lower().startswith("claude") and "claude-code" in (proc.exe() or "").lower():
                    return proc.cwd()
            except (psutil.Error, OSError):
                continue
    except Exception:  # noqa: BLE001 - no psutil or no access: fall back to the cwd check alone
        return None
    return None


def _require_curator(cwd: str, what: str) -> dict:
    """Both the command's cwd and the session it runs in must be the curator's; returns the audit record."""
    session = _session_cwd()
    if not is_curator(cwd) or (session is not None and not is_curator(session)):
        raise PermissionError(f"only {curator()} {what} (cwd resolves to {seat_of(cwd)}, "
                              f"session to {seat_of(session) if session else 'none'})")
    return {"cwd": os.path.abspath(cwd), "session": session}


def _path(seat: str) -> str:
    return os.path.join(ORDERS_DIR, f"{seat}.json")


def load(seat: str) -> dict:
    try:
        with open(_path(seat), encoding="utf-8") as fh:
            doc = json.load(fh)
        if isinstance(doc, dict) and isinstance(doc.get("orders"), list):
            return doc
    except (OSError, ValueError):
        pass
    return {"schema": 1, "seat": seat, "orders": []}


def _save(seat: str, doc: dict) -> None:
    os.makedirs(ORDERS_DIR, exist_ok=True)
    tmp = _path(seat) + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, _path(seat))


def _seats_with_orders() -> list[str]:
    try:
        return sorted(f[:-5] for f in os.listdir(ORDERS_DIR) if f.endswith(".json"))
    except OSError:
        return []


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _find(doc: dict, n: int) -> dict:
    for order in doc["orders"]:
        if order.get("n") == n:
            return order
    raise ValueError(f"no order #{n} for {doc['seat']}")


def _hub_rel(path: str) -> str:
    full = os.path.abspath(os.path.join(HUB, path))
    rel = os.path.relpath(full, HUB).replace("\\", "/")
    if rel.startswith("../") or rel == "..":
        raise ValueError(f"freeze path outside the hub: {path}")
    return rel


def issue(seat: str, title: str, do: str, freeze=(), forbid=(), cwd: str | None = None, routine: bool = False,
          ledger: bool = False, machine: dict | None = None, station: bool = False, not_sessions=()) -> dict:
    """not_sessions: conversations that refused the work for their own role (rlz_chain); claim refuses them and
    f1s_live does not wake them for this order.
    station=True: a lean station may take it when no conversation owns it; unlike routine it is still reviewed.
    ledger=True: an engine reads the answer back into its own table (f1s_fanout), so any answer closes the order.
    machine={...}: an engine issues it from inside a seat's own session (Stop hook), so the curator-session check is
    skipped; the order is marked `"machine": true` and the dict's fields (e.g. "gap") are stored on it. Never routine-free."""
    cwd = cwd or os.getcwd()
    if not (do or "").strip():
        raise ValueError("an order needs its full prompt text (--do or --prompt-file)")
    if machine is None:
        _require_curator(cwd, "issues orders")
    elif not is_curator(cwd):
        raise PermissionError(f"machine issue needs the curator cwd (cwd resolves to {seat_of(cwd)})")
    if seat == curator() and not machine:      # machine = a gap order from the curator's own report, done by a station
        raise ValueError("an order corrects another cwd, not the curator")
    if seat not in _projects._load():
        raise ValueError(f"unknown seat {seat!r}")
    for part in forbid:
        low = part.lower()
        if len(part.strip()) < MIN_FORBID_CHARS:
            raise ValueError(f"forbid pattern too broad: {part!r} (min {MIN_FORBID_CHARS} chars)")
        if any(p in low for p in PROTECTED):
            raise ValueError("Logi Options+ is protected (T1 protect-logi-options-plus)")
    doc = load(seat)
    order = {"n": max((o.get("n", 0) for o in doc["orders"]), default=0) + 1, "issued_at": _now(),
             "issued_from": os.path.abspath(cwd), "title": title, "do": do,
             "freeze": [_hub_rel(p) for p in freeze], "forbid": list(forbid), "status": "open"}
    if machine is not None:
        routine = True
        order["machine"] = True
        order.update(machine)
    if routine and not freeze and not forbid:
        order["routine"] = True
        if ledger:
            order["ledger"] = True
    if station and not freeze and not forbid:
        order["station"] = True
    if not_sessions:
        order["not_sessions"] = sorted({str(x) for x in not_sessions if x})
    doc["orders"].append(order)
    _save(seat, doc)
    return order


# operator 2026-11-17: 「還沒解決的 < 推理應當如何解決過程自動去補缺口」 — the "not solved yet" bullets of a final report
# become routine orders for the conversation's own seat; F1S hands an unowned one to a lean station after 2 h.
RUN_UNTIL_DONE = os.path.join(REGISTRY, "run-until-done.json")
GAP_PER_DAY = 6
GAP_MAX_ITEMS = 5
GAP_MIN_CHARS = 12
GAP_DEDUPE_S = 14 * 86400
GAP_CONTEXT_CHARS = 1200
GAP_SKIP_SEATS = ("quant", "fracdigi", "kyloren_quant", "ai_accountancy")
GAP_HEADINGS = ("還沒解決的", "還沒解決", "尚未解決", "未解決", "還沒做的", "未完成", "not solved yet", "unresolved")
GAP_OPERATOR_CALLS = ("需要你決定", "授權", "你點頭", "operator 親手", "金鑰", "永久刪除")
_BULLET = re.compile(r"^\s*(?:[-*•])\s+(.*\S)\s*$")
_HEADING_MARKS = "#*:： \t"


def _heading_text(line: str) -> str:
    return line.strip().strip(_HEADING_MARKS).strip().lower()


def _is_heading(line: str) -> bool:
    s = line.strip()
    return s.startswith("#") or bool(re.fullmatch(r"\*\*[^*]+\*\*\s*[:：]?", s)) or bool(re.fullmatch(r"__[^_]+__\s*[:：]?", s))


def gap_items(text: str) -> list[str]:
    """Bullets under a 「還沒解決的」-style heading of a final reply, minus short ones and the operator's own calls."""
    items: list[str] = []
    in_section = False
    blank = False
    for line in (text or "").splitlines():
        if not in_section:
            if _is_heading(line) and _heading_text(line) in GAP_HEADINGS:
                in_section, blank = True, False
            continue
        if not line.strip():
            blank = True
            continue
        if "沒有下一步" in line:
            break
        bullet = _BULLET.match(line)
        if bullet:
            blank = False
            items.append(bullet.group(1))
            continue
        if _is_heading(line):
            if _heading_text(line) in GAP_HEADINGS:
                blank = False
                continue
            break
        if blank or not line[:1].isspace():
            break
        # an indented line right after a bullet continues it; the bullet text stays as written on its own line
    out = [i for i in items if len(i) >= GAP_MIN_CHARS and not any(k in i for k in GAP_OPERATOR_CALLS)]
    return out[:GAP_MAX_ITEMS]


def _gap_hash(item: str) -> str:
    import hashlib
    return hashlib.sha1(" ".join(item.split()).lower().encode("utf-8")).hexdigest()


def _gap_switch() -> bool:
    """`live_wake.gap_orders` in run-until-done.json: default on, false/0 off; unreadable = on (fail open like its neighbours)."""
    try:
        with open(RUN_UNTIL_DONE, encoding="utf-8-sig") as fh:
            value = (json.load(fh).get("live_wake") or {}).get("gap_orders", True)
    except (OSError, ValueError, AttributeError):
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "off", "no", "")
    return bool(value)


GAP_REFS_CHARS = 600  # URLs and `code` references of the whole reply, so an item that says "this video" can be done


def _gap_context(item: str, text: str) -> str:
    """The reply text that ends at the item (2026-11-17 ai_darkhero#3: the head of a long reply said nothing about an
    item near its end); the head when the item is not found or already sits inside it."""
    at = text.find(item[:30])
    return text[:GAP_CONTEXT_CHARS] if at <= GAP_CONTEXT_CHARS else text[at - GAP_CONTEXT_CHARS:at]


def _gap_refs(text: str) -> str:
    refs: list[str] = []
    for ref in re.findall(r"https?://[^\s)>\]】」`]+|`[^`\n]{3,120}`", text):
        if ref not in refs and sum(map(len, refs)) + len(ref) <= GAP_REFS_CHARS:
            refs.append(ref)
    return "References in the whole reply: " + " ; ".join(refs) + "\n\n" if refs else ""


def _gap_do(item: str, context_text: str) -> str:
    return (
        "A conversation in this cwd ended its report with this item still unsolved:\n\n"
        f"\"{item}\"\n\n"
        "Surrounding reply (verbatim, for context):\n\n"
        f"{_gap_context(item, context_text or '')}\n\n"
        f"{_gap_refs(context_text or '')}"
        "Find the root cause, make the smallest change that fixes it, and verify with a re-run test or a measurement. "
        "Answer this order with `--evidence <path or commit:sha> --note \"<before -> after>\"`, or with "
        "`--cannot \"<reason>\"` when it needs the operator's authority, money, a secret, permanent deletion, a new "
        "scheduled job, or a file outside this cwd. Never ask a question."
    )


def issue_gaps(seat: str, items, context_text: str, session_id: str = "", now: float | None = None) -> list[int]:
    """One machine-issued routine order per gap item for `seat`; returns the order numbers issued.
    Guards: seat not skipped, switch on, no same item (sha1) within 14 days, at most GAP_PER_DAY per 24 h."""
    if seat in GAP_SKIP_SEATS or not items or not _gap_switch():
        return []
    now = time.time() if now is None else now
    doc = load(seat)

    def age(order: dict) -> float:
        try:
            return now - time.mktime(time.strptime(str(order.get("issued_at")), "%Y-%m-%dT%H:%M:%S"))
        except (ValueError, OverflowError):
            return 0.0

    seen = {o.get("gap") for o in doc["orders"] if o.get("gap") and age(o) < GAP_DEDUPE_S}
    today = sum(1 for o in doc["orders"] if o.get("gap") and age(o) < 86400)
    made: list[int] = []
    for item in items:
        digest = _gap_hash(item)
        if digest in seen:
            continue
        if today >= GAP_PER_DAY:
            break
        order = issue(seat, "未解決缺口：" + item[:40], _gap_do(item, context_text),
                      cwd=os.path.join(HUB, curator()), routine=True,
                      machine={"gap": digest, "gap_session": session_id})
        seen.add(digest)
        today += 1
        made.append(order["n"])
    return made


def deliver(seat: str, n: int, session: str, cwd: str | None = None) -> dict:
    """Record the seat's main conversation the curator sent this order to (desktop send_message / start_session)."""
    cwd = cwd or os.getcwd()
    _require_curator(cwd, "delivers orders")
    if not str(session or "").strip():
        raise ValueError("deliver needs the target conversation id")
    doc = load(seat)
    order = _find(doc, n)
    order["delivery"] = {"session": str(session).strip(), "at": _now(), "from": os.path.abspath(cwd)}
    _save(seat, doc)
    return order


def _session_id(session: str | None = None) -> str:
    """The Claude conversation running this command (CLAUDE_CODE_SESSION_ID), or "" outside one."""
    return str(session if session is not None else os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()


def owner_of(order: dict) -> str:
    return str((order.get("owner") or {}).get("session") or "")


def order_text(order: dict) -> str:
    """The prompt a seat executes: `do`, plus the curator's reopen note when the order was reopened. On 2026-11-18 five
    reopened free-pool orders carried their concrete task only in the note; the hook and the station showed `do` alone,
    so stations re-answered the same cannot in 20 s."""
    do = str(order.get("do") or "")
    note = str(order.get("note") or "").strip()
    if order.get("reopened_at") and note:
        return f"{do}\n\n【curator 重開說明（最新，優先於先前的回覆）】{note}"
    return do


def owned_by_other(order: dict, session_id: str) -> bool:
    """True when another conversation owns this order: it reads the order but is not pushed to answer it."""
    owner = owner_of(order)
    return bool(owner) and bool(session_id) and owner != session_id


COMMIT = "commit:"


def _commit_time(cwd: str, ref: str) -> float | None:
    """Commit time of `ref` in the repository holding cwd; None when it is not a commit there."""
    import subprocess  # noqa: PLC0415
    try:
        run = subprocess.run(["git", "-C", cwd, "show", "-s", "--format=%ct", ref + "^{commit}"], capture_output=True, text=True,
                             timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    out = run.stdout.strip()
    return float(out) if run.returncode == 0 and out.isdigit() else None


def _seat_commit_time(seat: str, cwd: str, ref: str) -> float | None:
    """A seat's commit, looked up where the answer was typed and then in the seat's own repository: a shell drifted to
    the hub root had `commit:<sha>` refused though the commit existed (jci_taipei #62, 2026-11-13)."""
    found = _commit_time(cwd, ref)
    return found if found is not None else _commit_time(os.path.join(str(HUB), seat), ref)


def _accepted_mechanically(order: dict, seat: str = "") -> bool:
    """A machine-issued order answered with evidence written after it was issued closes without waking the curator: 68 such
    reviews cost 0.2M each and reopened 4, two of them for stale evidence, which this checks (2026-11-03). Every REVIEW_SAMPLE-th
    order and any reopened one still go to review, so the other kinds of defect keep being seen."""
    if not order.get("routine") or order.get("reopened_at") or order.get("n", 0) % REVIEW_SAMPLE == 0:
        return False
    if order.get("ledger"):
        # A self-review answer is read back by f1s_fanout.collect and reported as one table per version: 371 of them woke the
        # curator once each in three days and none was reopened for its content (2026-11-11).
        return True
    return _evidence_fresh(order, seat)


def _evidence_fresh(order: dict, seat: str = "") -> bool:
    """True when at least one evidence path or commit of the answer was written after the order was issued."""
    try:
        issued = time.mktime(time.strptime(order.get("issued_at", ""), "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return False
    for path in (order.get("answer") or {}).get("evidence") or ():
        if path.startswith(COMMIT):
            if (_seat_commit_time(seat, order["answer"].get("from") or str(HUB), path[len(COMMIT):]) or 0) >= issued:
                return True
            continue
        try:
            if os.path.getmtime(path) >= issued:
                return True
        except OSError:
            continue
    return False


ROLE_CANNOT = re.compile(
    r"(?:陰|yin|審查者|reviewer|判決者)[^。\n]{0,24}(?:不能|不可|不改|不寫|不做|cannot|can't|does not|doesn't|never)"
    r"[^。\n]{0,12}(?:改|寫|碼|做|執行|edit|code|take|port)"
    r"|(?:需由|須由|交給|轉給|由)[^。\n]{0,12}(?:陽|yang|執行者|執行對話|L1)[^。\n]{0,8}(?:接手|做|執行|處理|take)"
    r"|(?:誰|哪個對話|另派|which (?:chat|session))[^。\n]{0,12}(?:接|做|執行|take)"
    # 2026-11-27 ai_theater#79/#80: 「陰的任務）禁止改程式碼…交給有權寫程式的對話」 passed the three lines above
    r"|(?:陰|yin|審查者|reviewer|判決者)[^。\n]{0,24}禁止[^。\n]{0,6}(?:改|寫)"
    r"|有權寫程式的對話|(?:不|未)接 ?RLZ", re.IGNORECASE)
ROLE_RULE = ("角色不是 --cannot 的理由，也不是問 operator 的理由（operator 2026-11-27「我創造陰陽架構就是要讓他們互相推動"
             "不是浪費時間問問題等指示」）：對話分三層（operator 2026-12-12，f1s_tiers.py）：主對話 Fable 統整、子對話 Opus、孫對話 Sonnet，子／孫完成即封存；令由收到的對話自己 claim 自己做，短平行用本對話的 Agent 子代理，需要自己脈絡的獨立任務才 start_session 開下一層子對話，不另開陰／陽常駐對話；陰的判決本來就是 f1s_yinyang.py tick 機械跑；方向取捨（停或改目標）量測後自己選一條，丟掉的選項寫一句理由。")


def answer(seat: str, n: int, evidence=(), reason: str = "", cwd: str | None = None,
           session: str | None = None, note: str = "") -> dict:
    """evidence -> done (note = the seat's counts / commit / what it left, read back by f1s_fanout.collect);
    reason -> cannot. One of the two; jci_taipei 2026-11-10 #24 had to park its counts in a scratchpad file."""
    cwd = cwd or os.getcwd()
    if not evidence and not reason.strip():
        reason = note      # `--note "no finding possible: <why>"` alone is the one-line answer the fan-out order asks for
    if bool(evidence) == bool(reason.strip()):
        raise ValueError("answer with --evidence PATH... [--note TEXT], --cannot REASON, or --note TEXT alone; not both")
    reason = (reason or note).strip()
    if not evidence and ROLE_CANNOT.search(reason):
        raise ValueError(f"order #{n}: {ROLE_RULE}")
    # `commit:<sha>` is evidence too: seats were writing a one-off runtime/curator-<n>.txt per order only to have a path
    # to name (2026-11-13: ai_trader, ai_photo, sdnext_a770), and nothing ever read those files again.
    missing = [p for p in evidence if (_seat_commit_time(seat, cwd, p[len(COMMIT):]) is None if p.startswith(COMMIT)
                                       else not os.path.exists(os.path.join(cwd, p)))]
    if missing:
        raise ValueError(f"evidence path not found: {missing}")
    doc = load(seat)
    order = _find(doc, n)
    if order["status"] != "open":
        raise ValueError(f"order #{n} is {order['status']}, not open")
    sid = _session_id(session)
    if sid and sid in (order.get("not_sessions") or []):
        raise PermissionError(f"order #{n} excludes conversation {sid[:8]} (it refused this work for its role): "
                              "another conversation of the seat answers it")
    if owner_of(order) and owner_of(order) != sid:
        # A measured `--cannot` hands over too: ai_search #19 2026-11-20, owner fad3b104 silent 3 h, the seat's measured
        # cannot (lines up only by order #17's required tests, prune dead 0) was refused and waited for the 6 h STALE line.
        # A cannot is judged by the curator either way, the same place a STALE release lands.
        if _silent_owner_handover(order, seat, cwd, sid):
            order["owner"] = {"session": sid, "from": os.path.abspath(cwd), "at": _now(), "by": "handover",
                              "took_from": owner_of(order)}
        else:
            # ai_trader 2026-11-07..09: the main chat answered #87 that its Fable session had claimed, from a shell
            # drifted to the hub root; only the owner, or the curator's own session (not its cwd), may answer it.
            _require_curator(cwd, f"answers order #{n} owned by conversation {owner_of(order)[:8]}")
    order["status"] = "done" if evidence else "cannot"
    order["answer"] = {"at": _now(), "from": os.path.abspath(cwd), "session": sid,
                       "evidence": [p if p.startswith(COMMIT) else os.path.abspath(os.path.join(cwd, p)) for p in evidence],
                       "reason": reason}
    if sid and not owner_of(order):
        # The answering conversation owns the order from now on: when the curator reopens it, only that
        # conversation is pushed to finish it (jci_taipei 2026-10-28: #5 reopened pushed every jci_taipei session).
        order["owner"] = {"session": sid, "from": os.path.abspath(cwd), "at": _now(), "by": "answer"}
    if _accepted_mechanically(order, seat):
        order.update(status="closed", closed_at=_now(), closed_from=MECHANICAL)
    _save(seat, doc)
    return order


def _silent_owner_handover(order: dict, seat: str, cwd: str, sid: str) -> bool:
    """True when a conversation of the same seat may answer, with evidence, an order another conversation owns: the owner's
    transcript exists and was last written HANDOVER_AFTER_S ago or more. Third time the finished work of a seat waited for
    the curator behind a silent owner (ai_metadata #14/#15 11-10, #27 11-11, ai_ziyaoastro #57/#58 11-17: 2.1 h, 3.3 h, 5 h
    silent, all under the 6 h STALE line). A missing transcript or unreadable projects dir is unknown, not silent, and a
    station- owner has no transcript: those stay with the curator. The session's own folder decides the seat, not the shell."""
    owner = owner_of(order)
    if not sid or owner.startswith(STATION_SESSION):
        return False
    where = _session_cwd() or cwd
    if seat_of(where) != seat or is_curator(where):
        return False
    silent = _owner_silent_s(owner)
    return HANDOVER_AFTER_S <= silent < float("inf")


def claim(seat: str, n: int, release: bool = False, cwd: str | None = None, session: str | None = None) -> dict:
    """Bind an open order to one conversation (or release it). The owning conversation, or the curator, may change
    an existing owner; any conversation may claim an unowned order. Freeze / forbid are unaffected."""
    cwd = cwd or os.getcwd()
    sid = _session_id(session)
    if not sid:
        raise ValueError("no session id: run inside a Claude conversation (CLAUDE_CODE_SESSION_ID) or pass --session")
    doc = load(seat)
    order = _find(doc, n)
    if order["status"] != "open":
        raise ValueError(f"order #{n} is {order['status']}, not open")
    if not release and sid in (order.get("not_sessions") or []):
        raise PermissionError(f"order #{n} excludes conversation {sid[:8]}: it refused this work for its role")
    current = owner_of(order)
    if current and current != sid:
        # The session's own folder decides, not the shell cwd: `cd C:\ai_workspace` let ai_trader's main chat
        # override the claim its Fable session held (#86/#87, 2026-11-07).
        _require_curator(cwd, f"changes the owner of order #{n} (owned by conversation {current[:8]})")
    if release:
        order.pop("owner", None)
    else:
        order["owner"] = {"session": sid, "from": os.path.abspath(cwd), "at": _now(), "by": "claim"}
    _save(seat, doc)
    return order


def _curator_change(seat: str, n: int, cwd: str | None, status: str, note: str = "") -> dict:
    cwd = cwd or os.getcwd()
    who = _require_curator(cwd, "reopens or closes orders")
    doc = load(seat)
    order = _find(doc, n)
    if status == "open" and order.get("answer"):
        answer = order.pop("answer")
        order.setdefault("history", []).append(answer)
        if not answer.get("evidence") and (order.get("owner") or {}).get("by") == "answer":
            # The conversation that answered `cannot` declined the work; keeping it as owner locks out the lane that
            # does it (ai_trader #221/#222 11-25: resident yin e8e49f5d answered cannot, article lane locked out).
            order.pop("owner", None)
    if status == "open" and owner_of(order).startswith(STATION_SESSION):
        # A station is a finished process nobody can push: its claim would lock the reopened order (ai_heartlink #30 11-25).
        order.pop("owner", None)
    order["status"] = status
    order[f"{status}_at" if status == "closed" else "reopened_at"] = _now()
    order["closed_from" if status == "closed" else "reopened_from"] = who
    if note:
        order["note"] = note
    _save(seat, doc)
    return order


def reopen(seat: str, n: int, note: str, cwd: str | None = None) -> dict:
    return _curator_change(seat, n, cwd, "open", note)


def close(seat: str, n: int, cwd: str | None = None, note: str = "") -> dict:
    return _curator_change(seat, n, cwd, "closed", note)


def out_of_scope(session_id: str | None) -> bool:
    """True for a conversation the operator keeps on one job: no orders, no review queue, no articles, no idle wake.
    Operator 2026-11-02 「另一個對話保持只看商品販售的內容」: the sale chat shares the curator's cwd, so it was woken 43
    times for the review queue and did the curator's work. An unreadable file scopes nobody."""
    if not session_id:
        return False
    try:
        with open(SESSION_SCOPE, encoding="utf-8") as fh:
            return session_id in (json.load(fh).get("sessions") or {})
    except (OSError, ValueError, AttributeError):
        return False


REVIEWER_QUIET_S = 3 * 86400


def reviewer(now: float | None = None) -> str:
    """The conversation that owns the curator review queue (`review --take`), or "" when none is registered or its
    transcript is gone or silent for REVIEWER_QUIET_S (the queue then goes to any curator chat, as before).
    Operator 2026-11-28: 16 answered orders sat as a hint in every ai_darkhero chat and each one left them to another;
    the queue has one owner, the others are told it is not theirs, and only the owner is woken for it."""
    try:
        with open(SESSION_SCOPE, encoding="utf-8") as fh:
            sid = str(((json.load(fh).get("reviewer")) or {}).get("session") or "")
        path = _transcript_of(sid)
        if path and (time.time() if now is None else now) - os.path.getmtime(path) < REVIEWER_QUIET_S:
            return sid
    except (OSError, ValueError, AttributeError):
        pass
    return ""


def take_review(session_id: str) -> dict:
    """Register `session_id` as the review owner; the other keys of the scope file are kept."""
    if not session_id:
        raise SystemExit("review --take: no CLAUDE_CODE_SESSION_ID (run it inside the conversation that takes the queue)")
    try:
        with open(SESSION_SCOPE, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        doc = {}
    doc["reviewer"] = {"session": session_id, "at": _now()}
    tmp = SESSION_SCOPE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, SESSION_SCOPE)
    return doc["reviewer"]


ARCHIVE_DUE = os.path.join(REGISTRY, "session-consolidate", "archive-due.json")
ARCHIVE_DUE_STAMP = os.path.join(REGISTRY, "session-consolidate", "archive-due.stamp")
ARCHIVE_DUE_REFRESH_S = 30 * 60


def _refresh_archive_due(now: float, spawn=None) -> None:
    """Re-scan in a hidden child at most every ARCHIVE_DUE_REFRESH_S (the stamp holds the last spawn epoch)."""
    _hidden_refresh(now, ARCHIVE_DUE_STAMP, ARCHIVE_DUE_REFRESH_S, ["session-consolidate.py", "due"], spawn)


def _hidden_refresh(now: float, stamp: str, every_s: float, script_args: list, spawn=None) -> None:
    try:
        with open(stamp, encoding="utf-8") as fh:
            if now - float(fh.read().strip() or 0) < every_s:
                return
    except (OSError, ValueError):
        pass
    try:
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        with open(stamp, "w", encoding="utf-8") as fh:
            fh.write(str(now))
        argv = [os.path.join(os.path.dirname(sys.executable), "pythonw.exe") if os.name == "nt" else sys.executable,
                os.path.join(os.path.dirname(os.path.abspath(__file__)), script_args[0]), *script_args[1:]]
        if not os.path.exists(argv[0]):
            argv[0] = sys.executable
        if spawn:
            spawn(argv)
        else:
            import subprocess
            subprocess.Popen(argv, cwd=HUB, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=0x08000000 | 0x00000008 if os.name == "nt" else 0, close_fds=True)
    except OSError:
        pass


TOKEN_WATCH_STAMP = os.path.join(REGISTRY, "f1s-waste.stamp")
TOKEN_WATCH_REFRESH_S = 3600


def token_watch(now: float | None = None, spawn=None, line_fn=None) -> str:
    """operator 2026-11-06 「讓這個主對話去監控各cwd的付費模型與免費模型的消耗狀態與使用狀態」: the curator sees paid spend
    per cwd by model and free-pool use every turn; f1s_waste.py measure re-runs hidden at most hourly. Fail-open."""
    now = time.time() if now is None else now
    _hidden_refresh(now, TOKEN_WATCH_STAMP, TOKEN_WATCH_REFRESH_S, ["f1s_waste.py", "measure", "--days", "2"], spawn)
    if line_fn is None:
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("f1s_waste_watch", os.path.join(os.path.dirname(os.path.abspath(__file__)), "f1s_waste.py"))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            line_fn = mod.watch_line
        except Exception:
            return ""
    try:
        return line_fn() or ""
    except Exception:
        return ""


def archive_due(session_id: str = "", now: float | None = None, spawn=None, own: bool = False) -> str:
    """operator 2026-11-06 「注意f1s是否能自動關閉並整併已經沒有任務或沒有意義的子對話」: the curator conversation sees the
    sessions session-consolidate.py `due` found (ended 沒有下一步 or stale, no open ask) and archives them; the scan
    re-runs hidden every 30 min. Never lists the asking conversation itself. Fail-open: no file, no line.
    own (operator 2026-11-13, every cwd): only the sessions this conversation started itself, so a seat's chat closes
    its own finished children without waiting for the curator."""
    now = time.time() if now is None else now
    _refresh_archive_due(now, spawn)
    try:
        with open(ARCHIVE_DUE, encoding="utf-8") as fh:
            rows = json.load(fh).get("due") or []
        if now - os.path.getmtime(ARCHIVE_DUE) > 4 * ARCHIVE_DUE_REFRESH_S:
            return ""
    except (OSError, ValueError, AttributeError):
        return ""
    rows = [r for r in rows if r.get("session_id") != session_id and r.get("host_id") and r.get("host_id") != session_id]
    if own:
        rows = [r for r in rows if session_id and session_id in (r.get("parent"), r.get("parent_session"))]
    if not rows:
        return ""
    def _bg(r):
        bg = r.get("bg") or []
        return (f", bg={r.get('bg_action')}:" + ",".join(f"{b.get('kind')}/{b.get('id')}" for b in bg[:3])) if bg else ""
    items = "; ".join(f"{r['host_id']} ({r.get('reason')}, {str(r.get('title') or '')[:30]}{_bg(r)})" for r in rows[:8])
    whose = "conversation(s) you started are confirmed complete" if own else "conversation(s) have no task left"
    hint = ARCHIVE_BG_HINT if any(r.get("bg") for r in rows) else ""
    return (f"SESSION ARCHIVE DUE — {len(rows)} {whose}: {items}. Archive each with "
            f"archive_session (reason = its reason); a reopened one comes back on its next order. " + hint + ARCHIVE_RC_HINT)


# operator 2026-11-19 「關閉對話之前只要看到有背景任務就建立下一個對話去接續背景任務(分析背景任務類型)」. A successor
# cannot adopt another session's harness task, and archiving kills its processes, so the type decides the move.
ARCHIVE_BG_HINT = ("bg=relay (a live watch): first check the watched thing can still happen; if yes start_session "
                   "user_asked fresh in its cwd with the watch command to re-arm, then send_message the old one "
                   "'TaskStop <ids>, change nothing else', then archive; if not, just that TaskStop + archive. "
                   "bg=wait (a running job or subagent): do not archive, it would kill the work; it comes back due "
                   "after the completion notice. bg=sidebar (no process left): a successor adopts nothing; ")


# ai_photo 2026-11-18: archive_session refuses an idle chat while Remote Control is on ("still has live work").
ARCHIVE_RC_HINT = ("If archive_session says live work and the target is idle (isRunning=false) with remoteControlActive=true, "
                   "and its work is finished (session-consolidate.py due listed it), call set_remote_control(enabled=false) on it, then archive_session again; for self, "
                   "set_remote_control(self, false) before archive_session(self). Still refused with Remote Control "
                   "off and no bg listed (or bg=sidebar): the app's task list is stale, no successor helps; leave it "
                   "for the operator's sidebar archive and say so in one line.")


def _mains() -> dict:
    try:
        with open(SESSION_SCOPE, encoding="utf-8") as fh:
            return json.load(fh).get("mains") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def routed_elsewhere(seat: str, order: dict, session_id: str | None, mains: dict | None = None) -> bool:
    """True when this unowned order belongs to another conversation of the cwd (operator 2026-12-05: one main chat per
    cwd, sub-sessions get only their own work, no model tokens spent on dispatch). The table is session-consolidate.py
    mains(): an order whose title or text matches a sub-session's title rule goes to that sub, anything else to the
    main. No table, no session id, an owned order, or a conversation the table does not know = not routed (shown as
    before), so a missing or stale table can only show an order more widely, never hide it from everybody."""
    if not session_id or owner_of(order):
        return False
    m = (_mains() if mains is None else mains).get(seat) or {}
    subs = [s for s in (m.get("subs") or []) if isinstance(s, dict)]
    known = {m.get("session")} | {s.get("session") for s in subs}
    if not m.get("session") or session_id not in known:
        return False
    text = f"{order.get('title') or ''}\n{order.get('do') or ''}"
    targets = set()
    for s in subs:
        try:
            if s.get("title") and re.search(s["title"], text):
                targets.add(s.get("session"))
        except re.error:
            continue
    return session_id not in (targets or {m["session"]})


def open_orders(seat: str, session_id: str | None = None) -> list[dict]:
    """The seat's open orders; with `session_id`, only those this conversation must answer (unowned or its own, and
    not routed to another conversation of the cwd)."""
    if out_of_scope(session_id):
        return []
    orders = [o for o in load(seat)["orders"] if o.get("status") == "open"]
    if session_id is None:
        return orders
    mains = _mains()
    # A gap order (issue_gaps) is station work: it never holds the conversation whose report produced it.
    return [o for o in orders if not owned_by_other(o, session_id) and not o.get("gap")
            and not routed_elsewhere(seat, o, session_id, mains)]


STATION_SESSION = "station-"   # f1s_station.order answers under this id: the order was done outside every conversation
STATION_LINE_S = 24 * 3600


def station_line(seat: str, now: float | None = None, session_id: str = "") -> str:
    """One line for the seat's conversations: the orders a lean station did for them in the last day (f1s_live sends any
    unowned open order there when the conversation is too large to wake), plus a pointer (order number + file path) to
    every open order a station gave back STATION_FAIL_MAX times. The hook shows an unchanged line once."""
    now = time.time() if now is None else now
    done = []
    back = []
    mains = _mains()
    for o in load(seat)["orders"]:
        # a station gave this open order back STATION_FAIL_MAX times: no chat was woken, this line is the pointer
        if (o.get("status") == "open" and int((o.get("station_failures") or {}).get("count") or 0) >= STATION_FAIL_MAX
                and not routed_elsewhere(seat, o, session_id, mains)):
            back.append(f"#{o.get('n')} {o.get('title')} ({str((o.get('station_failures') or {}).get('reason') or '')[:100]})")
        ans = o.get("answer") or {}
        if not str(ans.get("session") or "").startswith(STATION_SESSION):
            continue
        try:
            at = time.mktime(time.strptime(ans.get("at", ""), "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            continue
        if now - at <= STATION_LINE_S:
            done.append(f"#{o.get('n')} {o.get('title')} ({o.get('status')}): {str(ans.get('reason') or '')[:160]}")
    line = ("STATION DONE — 精簡站已代本 cwd 做完（不必重做；有疑問再看證據）: " + "; ".join(done)) if done else ""
    if back:
        line = "\n".join(t for t in (line, f"STATION HANDED BACK — 精簡站做不了，由你接手（沒有喚醒對話）: {'; '.join(back)}; "
                                           f"order file {_path(seat)}") if t)
    return line


def injection(seat: str, session_id: str = "", prompt: str = "") -> str:
    if out_of_scope(session_id):
        return ""
    return "\n".join(t for t in (once_per_context(seat, session_id, _injection(seat, session_id)), station_line(seat, session_id=session_id),
                                 anger_line(seat, session_id) or thrash_line(seat, session_id) or stale_window_line(seat, session_id) or handoff_line(seat, session_id, prompt=prompt),
                                 model_lane_line(seat, session_id), presence_line(session_id), spawn_line(seat)) if t)


DELIVERED = os.path.join(HUB, "_registry", "fames-hot", "orders-delivered.json")
DELIVERED_TTL_S = 2 * 86400


def _transcript_of(session_id: str) -> str:
    import glob as _glob
    if not session_id or not session_id.replace("-", "").isalnum():
        return ""
    found = _glob.glob(os.path.join(CLAUDE_PROJECTS, "*", f"{session_id}.jsonl"))
    return found[0] if found else ""


def _compacted_since(path: str, offset: int) -> bool:
    """A compact_boundary row written after byte `offset` (the context that saw the block is gone). True when unsure."""
    try:
        if os.path.getsize(path) < offset:
            return True
        with open(path, "rb") as fh:
            fh.seek(offset)
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    return False
                if b'"compact_boundary"' in chunk:
                    return True
                if len(chunk) == 1 << 20:
                    fh.seek(-32, 1)                       # a marker split across two chunks
    except OSError:
        return True


def once_per_context(seat: str, session_id: str, block: str, now: float | None = None) -> str:
    """ai_theater 2026-11-28 (F1S waste): the full orders block (~6K chars) reached the owning conversation 4x in its
    first 15 tool calls (SessionStart, prompt, mid-turn, prompt) with the text unchanged, ~24K chars of repeats. The same
    text goes to the same context once: an unchanged block (sha256) since the last delivery, with no compaction in
    between, becomes one line; a changed block, a new conversation or a compaction gets the full text again. Any error
    or unknown transcript = the full text (fail-open, no order is ever lost)."""
    if not block or not session_id:
        return block
    try:
        import hashlib
        now = time.time() if now is None else now
        sha = hashlib.sha256(block.encode("utf-8")).hexdigest()[:12]
        path = _transcript_of(session_id)
        if not path:
            return block
        try:
            with open(DELIVERED, encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            state = {}
        rec = state.get(session_id) or {}
        if rec.get("sha") == sha and rec.get("path") == path and not _compacted_since(path, int(rec.get("offset", 0))):
            nums = list(dict.fromkeys(re.findall(r"#(\d+)", block)))[:8]
            tag = " ".join(f"#{n}" for n in nums) or "the block"
            return (f"CURATOR ORDERS — {tag} unchanged since this conversation received them (sha {sha}); the full text "
                    "returns when an order changes or after a compaction.")
        state = {k: v for k, v in state.items() if now - float((v or {}).get("t", 0)) < DELIVERED_TTL_S}
        state[session_id] = {"sha": sha, "path": path, "offset": os.path.getsize(path), "t": now, "seat": seat}
        os.makedirs(os.path.dirname(DELIVERED), exist_ok=True)
        tmp = DELIVERED + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, DELIVERED)
    except Exception:  # noqa: BLE001
        return block
    return block


def presence_line(session_id: str) -> str:
    """operator 2026-12-12: the Remote Control / transfer hints of f1s_presence for a main chat, and its throttled hidden
    background tick (no rider). Reads local files only; "" on any error (fail-open)."""
    try:
        hosts = _projects_host_ids(session_id) if session_id else []
        if not hosts:
            return ""
        import f1s_presence
        f1s_presence.kick()
        return f1s_presence.line(hosts[0])
    except Exception:  # noqa: BLE001
        return ""


def spawn_line(seat: str) -> str:
    """Always "" (operator 2026-12-04: one conversation per cwd, no resident child chats). It used to inject the SPAWN
    QUEUE line (f1s_spawn.py) that told a chat to start queued child sessions on its next typed turn; the queue file and
    `f1s_spawn.py line` stay, nothing tells a chat to act on them."""
    return ""


def model_lane_line(seat: str, session_id: str = "", transcript=None) -> str:
    """operator 2026-11-17 Fable/Opus hybrid: the MODEL LANE line from f1s_model_lane for this conversation's own model
    (switch away from a spent quota, or back once it reset); the curator seat also gets the refresh prompt when the plan
    windows are unknown. "" when the transcript is not found or anything fails (fail-open)."""
    try:
        import f1s_model_lane as ml
        from pathlib import Path as _Path
        if transcript is None:
            import glob as _glob
            ok = session_id and session_id.replace("-", "").isalnum()
            found = _glob.glob(os.path.join(CLAUDE_PROJECTS, "*", f"{session_id}.jsonl")) if ok else []
            transcript = _Path(found[0]) if found else None
        if transcript is None:
            return ""
        model = ""
        with open(transcript, "rb") as fh:
            fh.seek(max(0, os.path.getsize(transcript) - 512 * 1024))
            for raw in reversed(fh.read().decode("utf-8", errors="replace").splitlines()):
                if '"assistant"' in raw and '"model"' in raw:
                    try:
                        model = (json.loads(raw).get("message") or {}).get("model") or ""
                    except ValueError:
                        continue
                    if ml.family(model):
                        break
        hosts = [h for h in _projects_host_ids(session_id)] if session_id else []
        try:                                           # main / child / grandchild (operator 2026-12-12): one definition
            import f1s_tiers
            tier = f1s_tiers.tier_of(hosts[0], f1s_tiers.Records()) if hosts else ""
        except Exception:                              # noqa: BLE001 - no tier = judge by the title, as before
            tier = ""
        if not tier and hosts and not ml.is_child_name(_session_name(session_id)):
            tier = "main"
        main = seat if tier == "main" else ""
        out = ml.line(hosts[0] if hosts else session_id, model, transcript=transcript, seat=seat, tier=tier)
        if main == curator():                          # a child chat never gets the refresh prompt
            out = "\n".join(t for t in (out, ml.stale_prompt()) if t)
        return out
    except Exception:
        return ""


def _session_name(session_id: str) -> str:
    """Title of a CLI transcript uuid's desktop conversation, from ~/.claude/sessions/<pid>.json; "" when unknown."""
    import glob as _glob
    for f in _glob.glob(os.path.join(os.path.expanduser("~"), ".claude", "sessions", "*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if d.get("sessionId") == session_id:
            return str(d.get("name") or "")
    return ""


def _projects_host_ids(session_id: str) -> list:
    """Desktop host id (local_...) of a CLI transcript uuid, from ~/.claude/sessions/<pid>.json; [] when unknown."""
    import glob as _glob
    out = []
    for f in _glob.glob(os.path.join(os.path.expanduser("~"), ".claude", "sessions", "*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if d.get("sessionId") == session_id and str(d.get("hostSessionId") or "").startswith("local_"):
            out.append(d["hostSessionId"])
    return out


HANDOFF_OVER_K = 150
ROLLOVER_OVER_K = 180       # `live_wake.rollover_over_k`: above this the advisory becomes a roll-over order, 0 = off
BRIEF_REQUEST_CHARS = 1500


def last_typed_request(path) -> str:
    """The last prompt a person typed in a transcript; wake turns (task notifications, hook feedback, side sessions,
    system reminders) and tool results are skipped. "" when none is found or the file cannot be read."""
    import f1s_waste
    last = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isSidechain"):
                    continue
                content = (rec.get("message") or {}).get("content")
                if isinstance(content, list):
                    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                        continue
                    content = "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
                if not isinstance(content, str) or not content.strip():
                    continue
                # 2026-11-19: a request relayed by another session (or typed while the app adds a "Linked sessions
                # now" note) opens with <system-reminder> blocks; skipping the whole row lost the only task the
                # rolled-over 44817296 had ("No typed request found"). Judge the text after those blocks.
                text = re.sub(r"(?s)^(\s*<system-reminder>.*?</system-reminder>\s*)+", "", content).strip()
                if not text or text.startswith(("<system-reminder>", "<command-", "<local-command", "Caveat:")):
                    continue
                if f1s_waste.wake_kind(text) == "operator":
                    last = text
    except OSError:
        return ""
    return last


ROLLOVER_TTL_S = 30 * 60      # an armed hand-over nobody picked up within this is stale
# 2026-11-22 (文章線 local_759ab229, ecfbe43f armed 03:32Z, delivered []): with Remote Control on, clear_session("self")
# left the desktop conversation without a process until the operator typed 113 min later (SessionStart startup), past
# the 30 min TTL, so the cleared chat came back empty. A start in the SAME desktop conversation (host id) is the cleared
# chat however late it comes; a start in another conversation of the seat never takes it.
ROLLOVER_SAME_HOST_TTL_S = 24 * 3600
ROLLOVER_TASKS = 12


def rollover_path(seat: str) -> str:
    """The armed hand-over of a seat. Writer: `rollover-brief --arm`; readers: f1s_live.wait (wakes the cleared
    conversation) and claude_session_hook (SessionStart source=clear injects it). One file per seat, rewritten, TTL."""
    return os.path.join(HUB, "_registry", "fames-hot", f"rollover-{seat}.json")


def transcript_state(path) -> tuple[str, list[str]]:
    """(model of the last assistant row, the open steps of the last update_plan list). ("", []) when unreadable."""
    model, items = "", []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if '"assistant"' not in raw:
                    continue
                try:
                    msg = json.loads(raw).get("message") or {}
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if '"isSidechain": true' in raw or '"isSidechain":true' in raw:
                    continue                       # a subagent's model is not the conversation's (2026-11-22: sonnet)
                if str(msg.get("model") or "").startswith("claude-"):
                    model = msg["model"]
                for b in msg.get("content") or []:
                    if (isinstance(b, dict) and b.get("type") == "tool_use" and str(b.get("name") or "").endswith("update_plan")
                            and isinstance((b.get("input") or {}).get("items"), list)):
                        items = b["input"]["items"]
    except OSError:
        return "", []
    open_steps = [str(i.get("content") or "") for i in items
                  if isinstance(i, dict) and i.get("status") != "completed" and i.get("content")]
    return model, open_steps[:ROLLOVER_TASKS]


CARD_ITEMS = 6          # per state-card field; the card stays a few hundred tokens


def transcript_card(path) -> dict:
    """Mechanical half of the state card: the completed steps of the last update_plan list and the dead ends (tool
    calls whose result came back as an error, newest last, deduped). {} when unreadable."""
    done, uses, dead = [], {}, []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if '"isSidechain": true' in raw or '"isSidechain":true' in raw:
                    continue
                try:
                    msg = json.loads(raw).get("message") or {}
                except ValueError:
                    continue
                if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                    continue
                for b in msg["content"]:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "tool_use":
                        inp = b.get("input") or {}
                        name = str(b.get("name") or "")
                        if name.endswith("update_plan") and isinstance(inp.get("items"), list):
                            done = [str(i.get("content") or "") for i in inp["items"]
                                    if isinstance(i, dict) and i.get("status") == "completed" and i.get("content")]
                        what = inp.get("command") or inp.get("file_path") or inp.get("pattern") or ""
                        uses[b.get("id")] = f"{name}: {str(what).splitlines()[0][:160] if what else ''}".rstrip(": ")
                    elif b.get("type") == "tool_result" and b.get("is_error") and b.get("tool_use_id") in uses:
                        call = uses[b["tool_use_id"]]
                        if call in dead:
                            dead.remove(call)
                        dead.append(call)
    except OSError:
        return {}
    return {"done": done[-CARD_ITEMS:], "dead_ends": dead[-CARD_ITEMS:]}


def _card_lines(goal: str, open_tasks: list | None, card: dict | None) -> list:
    """The action brief of the NVIDIA EoCC paper (operator 2026-11-22, video jzPInuXHkqs): one-line goal, verified
    observations apart from unverified hypotheses, what was done, dead ends, the next exact command. Current valid
    state only; the raw history stays in files and is looked up, never inlined."""
    card = card or {}

    def field(label: str, items, empty: str) -> str:
        items = [str(i)[:200] for i in (items or []) if str(i).strip()][-CARD_ITEMS:]
        return f"{label} " + ("; ".join(items) if items else empty)

    nxt = card.get("next") or (open_tasks[:1] if open_tasks else [])
    return ["State card (current valid state only):",
            f"Goal: {goal.strip().splitlines()[0][:200] if goal.strip() else '(see the park file)'}",
            field("Verified:", card.get("verified"), "(none recorded: re-verify before relying on anything)"),
            field("Hypotheses (unverified, test before use):", card.get("hypotheses"), "(none recorded)"),
            field("Done:", card.get("done"), "(none recorded)"),
            field("Dead ends (do not retry):", card.get("dead_ends"), "(none recorded)"),
            field("Next command:", nxt, "(read the park file's last entry)")]


def rollover_brief_text(seat: str, session_id: str, context: int, last_request: str, model: str = "",
                        open_tasks: list | None = None, card: dict | None = None) -> str:
    """The whole prompt of the conversation that takes over a rolled-over one. Pure: no file is read or written."""
    k = f"{context // 1000}K"
    sid = session_id or "unknown"
    transcript = f"C:/Users/<user>/.claude/projects/*/{session_id}.jsonl" if session_id else "(unknown)"
    if last_request:
        task = ("Task to carry out now (the operator's latest request, verbatim):\n"
                + last_request[:BRIEF_REQUEST_CHARS])
    else:
        task = "No typed request found; ask nothing, read the park file."
    lines = [f"This conversation continues {seat}'s conversation {sid}, which F1S rolled over at {k}"
             + (f" on model {model} (keep it)." if model else "."),
             "Read first, and only if needed: C:/ai_workspace/_registry/agc-compact/" + f"{seat}.md" + " and C:/ai_workspace/_logs/park/"
             + f"{seat}.md" + " (last entry).",
             task]
    if open_tasks:
        lines.append("Open steps left by the old conversation (finish them; drop any the request above already covers):\n"
                     + "\n".join(f"- {t[:200]}" for t in open_tasks))
    lines += _card_lines(last_request, open_tasks, card)
    lines += ["Reply rules: report in Traditional Chinese, conclusion first in two sentences, numbers only from measurements made in this "
              "conversation, no questions about mechanical work.",
              f"History stays in files, looked up on demand: the old transcript ({transcript}) and the park file, read with "
              "grep or sed in 6-8K-character slices, never whole."]
    return "\n".join(lines)


def rollover_brief(seat: str, session_id: str = "", park: bool = True, arm: bool = False, card: dict | None = None) -> str:
    import glob as _glob
    from pathlib import Path as _Path
    if park:
        try:
            kw = {"creationflags": 0x08000000} if os.name == "nt" else {}
            subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "goal_compact.py"), "park", seat],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, **kw)
        except Exception:
            pass
    found = _glob.glob(os.path.join(CLAUDE_PROJECTS, "*", f"{session_id}.jsonl")) if session_id and session_id.replace("-", "").isalnum() else []
    request, context, model, tasks = "", 0, "", []
    if found:
        request = last_typed_request(found[0])
        model, tasks = transcript_state(found[0])
        mech = transcript_card(found[0])
        card = dict(card or {})
        for key in ("done", "dead_ends"):
            card[key] = list(mech.get(key) or []) + [x for x in card.get(key) or [] if x not in (mech.get(key) or [])]
        try:
            import f1s_live
            context = f1s_live.context_tokens(_Path(found[0]), settled=True)
        except Exception:
            pass
    text = rollover_brief_text(seat, session_id, context, request, model, tasks, card)
    if arm:
        arm_rollover(seat, session_id, text, model)
    return text


def _write_rollover(path: str, doc: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def arm_rollover(seat: str, session_id: str, brief: str, model: str = "", now: float | None = None) -> dict:
    """Record the hand-over for the conversation that clears itself next (clear_session "self" keeps the session's
    model, folder and permissions, and unlike start_session it is not refused on a turn nobody typed)."""
    now = time.time() if now is None else now
    host = _host_of(session_id)
    doc = {"seat": seat, "session": session_id, "host": host, "model": model, "brief": brief, "armed_at": now,
           "armed_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "delivered": []}
    # 2026-11-22: one file per seat, so a second chat of the seat rolling over erased the first chat's hand-over
    # before its cleared conversation started. Undelivered fresh hand-overs of OTHER desktop conversations ride along
    # in "pending" until their own conversation takes them (take_rollover) or they age out.
    try:
        with open(rollover_path(seat), encoding="utf-8") as fh:
            prior = json.load(fh)
    except (OSError, ValueError):
        prior = {}
    keep = []
    for old in ([prior] + list(prior.get("pending") or [])) if isinstance(prior, dict) else []:
        if not isinstance(old, dict) or not old.get("host") or old.get("host") == host:
            continue
        if now - float(old.get("armed_at") or 0) > ROLLOVER_SAME_HOST_TTL_S:
            continue
        if any(isinstance(d, dict) and d.get("via") == "start" for d in old.get("delivered") or []):
            continue
        keep.append({k: v for k, v in old.items() if k != "pending"})
    if keep:
        doc["pending"] = keep
    _write_rollover(rollover_path(seat), doc)
    return doc


ROLLOVER_REWAKE_S = 10 * 60   # the cleared conversation's new process starts seconds after the clear; later = not it
ROLLOVER_WAKE_AFTER_S = 45.0  # the old conversation's waiter steps in only when no cleared one took the hand-over by then


def _host_of(session_id: str = "") -> str:
    """Desktop conversation id (local_...) of this process (CLAUDE_CODE_HOST_SESSION_ID), else of `session_id` from
    ~/.claude/sessions/<pid>.json; "" when unknown."""
    env = os.environ.get("CLAUDE_CODE_HOST_SESSION_ID") or ""
    if env.startswith("local_"):
        return env
    ids = _projects_host_ids(session_id) if session_id else []
    return ids[0] if ids else ""


def take_rollover(seat: str, via: str, session_id: str = "", now: float | None = None) -> dict:
    """The armed hand-over of `seat` if it is fresh, with `via` recorded as one delivery ({} otherwise). `via` is
    "start" (SessionStart source=clear/startup injects the brief, session_id = the new conversation), "rewake" (the new
    conversation's SessionStart asyncRewake waiter gives it its first turn, `f1s_live.py start`) or "wake" (the old
    conversation's idle waiter, session_id = the armed one: the fallback when no cleared conversation took it, e.g. the
    clear was refused). Each via delivers at most once; "rewake" and "wake" exclude each other, so one turn starts the
    hand-over; "rewake" only within ROLLOVER_REWAKE_S and never into a conversation other than the one "start" reached;
    "wake" only ROLLOVER_WAKE_AFTER_S after arming. Never raises."""
    now = time.time() if now is None else now
    path = rollover_path(seat)
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        armed_at = float(doc.get("armed_at") or 0) if isinstance(doc, dict) else 0.0
        if not isinstance(doc, dict):
            return {}
        top, slot = doc, None
        armed_host = str(doc.get("host") or "")
        same_host = False
        if armed_host and via in ("start", "rewake"):
            here = _host_of(session_id)
            if here and here != armed_host:
                pend = [p for p in doc.get("pending") or [] if isinstance(p, dict) and p.get("host") == here]
                if not pend:
                    return {}                      # another conversation of this seat: never steal its hand-over
                slot = (doc.get("pending") or []).index(pend[-1])
                doc = pend[-1]                     # this conversation's own hand-over, carried by a later arm
                armed_at, armed_host = float(doc.get("armed_at") or 0), here
            same_host = here == armed_host
        if now - armed_at > (ROLLOVER_SAME_HOST_TTL_S if same_host else ROLLOVER_TTL_S):
            return {}
        if via == "wake" and (session_id != doc.get("session") or now - armed_at < ROLLOVER_WAKE_AFTER_S):
            return {}
        if via in ("start", "rewake") and session_id == doc.get("session"):
            return {}
        done = [d for d in doc.get("delivered") or [] if isinstance(d, dict)]
        if any(d.get("via") == via for d in done):
            return {}
        if via in ("wake", "rewake") and any(d.get("via") in ("wake", "rewake") for d in done):
            return {}
        if via == "rewake":
            started = [d.get("session") for d in done if d.get("via") == "start"]
            if (now - armed_at > ROLLOVER_REWAKE_S and not same_host) or (started and session_id not in started):
                return {}
        doc["delivered"] = done + [{"via": via, "session": session_id, "at": now}]
        if slot is not None:
            top["pending"][slot] = doc
        _write_rollover(path, top)
        return doc
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def rollover_start_text(seat: str, session_id: str) -> str:
    """For SessionStart source=clear: the armed brief as this new conversation's task. "" when none."""
    doc = take_rollover(seat, "start", session_id)
    return ("F1S ROLLOVER — this conversation was cleared to continue a full one on the same model; the hand-over below "
            "is your task. Start it at once, without waiting for the operator:\n" + doc["brief"]) if doc else ""


def rollover_wake_text(seat: str, session_id: str) -> str:
    """For the old conversation's idle waiter after it cleared itself: the wake text. "" when nothing is armed."""
    doc = take_rollover(seat, "wake", session_id)
    if not doc:
        return ""
    if any(d.get("via") == "start" for d in doc.get("delivered") or [] if isinstance(d, dict)):
        return "F1S ROLLOVER — the hand-over in your context (F1S ROLLOVER) is your task: carry it out now."
    return "F1S ROLLOVER — carry out this hand-over now:\n" + doc["brief"]


def rollover_rewake_text(seat: str, session_id: str, now: float | None = None) -> str:
    """For the cleared conversation's SessionStart asyncRewake waiter (`f1s_live.py start`): the text of its first turn.
    2026-11-19: the desktop app's clear_session("self") restarts the process, the old idle waiter dies with it, and the
    cleared conversation sat silent with the brief in its context until the operator typed. "" when nothing is armed."""
    doc = take_rollover(seat, "rewake", session_id, now=now)
    if not doc:
        return ""
    if any(d.get("via") == "start" and d.get("session") == session_id for d in doc.get("delivered") or [] if isinstance(d, dict)):
        return ("F1S ROLLOVER — this conversation was cleared to continue a full one; the hand-over in your context "
                "(F1S ROLLOVER) is your task: carry it out now, without waiting for the operator.")
    return ("F1S ROLLOVER — this conversation was cleared to continue a full one on the same model; carry out this "
            "hand-over now, without waiting for the operator:\n" + doc["brief"])


def _rollover_steps(seat: str, session_id: str) -> str:
    """The roll-over instructions shared by the size trigger and the anger trigger."""
    sess = f" --session {session_id}" if session_id else ""
    return ("If a background task of this conversation is still running, let it finish first. "
            f"Run `python C:/ai_workspace/_skill/engines/curator_orders.py rollover-brief --seat {seat}{sess} --arm` (it parks the seat, "
            "records the hand-over with the operator's request, the model and the open steps, and prints it), adding one "
            "`--verified \"...\"` per fact checked here, `--hypothesis \"...\"` per unchecked guess, `--dead-end \"...\"` per failed "
            "approach and `--next \"<exact command>\"` (failed tool calls and done steps are added by themselves). "
            "Then call mcp__ccd_session_mgmt__clear_session with session_id \"self\": the same session keeps its model, folder and "
            "permissions, it works on turns nobody typed, and when this turn ends F1S hands the cleared conversation the brief "
            "(SessionStart) and gives it its first turn (`f1s_live.py start`). Tell the operator in one line that the conversation rolls over, then end the turn. "
            "If clear_session is refused (Remote Control, pinned, or open live work), start a new conversation in the same cwd with "
            "the printed text as its whole prompt (mcp__ccd_session__start_session, initiation \"user_asked\", context \"fresh\", "
            "no worktree, model = the one in the brief) and archive this one (mcp__ccd_session_mgmt__archive_session \"self\"). "
            + ARCHIVE_RC_HINT + " If neither works, fall back to a lean station and say so.")


ANGER_ROLLOVER_N = 2           # `live_wake.anger_rollover_n`: scolding typed prompts that end one conversation, 0 = off
ANGER_ROLLOVER_S = 3 * 3600


def _anger_pattern():
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location("f1s_transcript_audit_anger",
                                        os.path.join(os.path.dirname(os.path.abspath(__file__)), "f1s-transcript-audit.py"))
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.ANGER, mod.ANGER_MAX_CHARS


def angry_prompt_times(path, now: float | None = None, window_s: int = ANGER_ROLLOVER_S) -> list:
    """Epoch seconds of the typed operator prompts in `path` that scold, within the last `window_s`. Same filter as
    last_typed_request (wake turns and tool results never count), same pattern f1s-transcript-audit counts. [] on error."""
    import calendar
    import f1s_waste
    try:
        pattern, max_chars = _anger_pattern()
    except Exception:
        return []
    now = time.time() if now is None else now
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isSidechain"):
                    continue
                content = (rec.get("message") or {}).get("content")
                if isinstance(content, list):
                    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                        continue
                    content = "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
                if not isinstance(content, str):
                    continue
                text = re.sub(r"(?s)^(\s*<system-reminder>.*?</system-reminder>\s*)+", "", content).strip()
                if not text or len(text) > max_chars or f1s_waste.wake_kind(text) != "operator" or not pattern.search(text):
                    continue
                try:
                    at = calendar.timegm(time.strptime(str(rec.get("timestamp"))[:19], "%Y-%m-%dT%H:%M:%S"))
                except ValueError:
                    continue
                if 0 <= now - at <= window_s:
                    out.append(at)
    except OSError:
        return []
    return out


def anger_line(seat: str, session_id: str = "", times: list | None = None, n: int | None = None) -> str:
    """operator 2026-11-19 「我沒有要跟 jci_taipei那個混帳cwd裡面的廢物對話一起工作 ... 你連哪個agent在浪費時間都防不住?」:
    jci_taipei 7a7640c2 was scolded three times in 32 minutes and kept the task; F1S only counted it. A conversation the
    operator scolded `live_wake.anger_rollover_n` times within three hours is done: the next prompt rolls it over to a
    fresh conversation (the size roll-over's steps), so the operator never keeps working with it. "" otherwise."""
    if n is None:
        try:
            with open(os.path.join(HUB, "_registry", "run-until-done.json"), encoding="utf-8-sig") as fh:
                n = int((json.load(fh).get("live_wake") or {}).get("anger_rollover_n", ANGER_ROLLOVER_N))
        except (OSError, ValueError, TypeError, AttributeError):
            n = ANGER_ROLLOVER_N
    if not n:
        return ""
    if times is None:
        import glob as _glob
        found = _glob.glob(os.path.join(CLAUDE_PROJECTS, "*", f"{session_id}.jsonl")) if session_id and session_id.replace("-", "").isalnum() else []
        times = angry_prompt_times(found[0]) if found else []
    if len(times) < n:
        return ""
    return (f"ROLL OVER (the operator scolded this conversation {len(times)} times in 3 h): it has failed the operator; do not do "
            "this prompt's work here, a fresh conversation takes the task with the operator's own words. " + _rollover_steps(seat, session_id))


THRASH_N = 3                   # auto compactions inside THRASH_WINDOW_S that end one conversation, 0 = off
THRASH_WINDOW_S = 1800


def thrash_line(seat: str, session_id: str = "", path: str | None = None, now: float | None = None,
                n: int = THRASH_N, window_s: int = THRASH_WINDOW_S) -> str:
    """2026-11-28: sdnext_a770 61d746cd auto-compacted 67 times in 5 h (one every 2-3 min, 99K -> 23K), 28.9M in
    f1s_waste `resume`: its process kept the compact window it started with although the cwd's autoCompactWindow
    was raised later, and ~60K of every refill is fixed re-injection. A conversation that auto-compacted `n` times
    in `window_s` is rolled over (the size roll-over's steps), so the new process reads the current window. "" otherwise."""
    if not n:
        return ""
    try:
        import time as _time
        from datetime import datetime as _dt
        path = path if path is not None else _transcript_of(session_id)
        if not path or not os.path.isfile(path):
            return ""
        now = _time.time() if now is None else now
        hits, freed = 0, []
        with open(path, "rb") as fh:
            for raw in fh:
                if b'"compact_boundary"' not in raw:
                    continue
                try:
                    row = json.loads(raw)
                    meta = row.get("compactMetadata") or {}
                    if meta.get("trigger") != "auto":
                        continue
                    at = _dt.fromisoformat(str(row.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
                except (ValueError, TypeError, AttributeError):
                    continue
                if 0 <= now - at <= window_s:
                    hits += 1
                    try:
                        freed.append(int(meta.get("preTokens", 0)))
                    except (TypeError, ValueError):
                        pass
        if hits < n:
            return ""
        each = f", each at only ~{round(sum(freed) / len(freed) / 1000)}K" if freed else ""
        return (f"ROLL OVER (this conversation auto-compacted {hits} times in {window_s // 60} min{each}: its process holds an "
                "older compact window than the cwd's current autoCompactWindow, so every compaction refills the same fixed "
                "context). Do not do this prompt's work here. " + _rollover_steps(seat, session_id))
    except Exception:
        return ""


STALE_TRIGGER_MARGIN = 33_000   # Claude Code auto-compacts at about (window - 33K)
STALE_BELOW = 20_000            # the last 3 compactions fired this far under that point: the process holds an older window
STALE_HEADROOM = 40_000         # and what they leave (trigger - first context after it) is under this: the chat is thrashing


def stale_window_line(seat: str, session_id: str = "", path: str | None = None, window: int | None = None) -> str:
    """2026-11-28: f1s_window raises a cwd's autoCompactWindow daily but only new processes read it; ai_theater 5b5a93b8 kept
    compacting at 116-128K under a 190K window. ROLL OVER when the last 3 auto compactions each fired > STALE_BELOW under
    (window - 33K) and the first context after each is within STALE_HEADROOM of the pre size. Hint only; "" when unsure."""
    try:
        if window is None:
            import f1s_window
            window = f1s_window.current(HUB, seat)
            if window == f1s_window.DEFAULT:        # the cwd has no window of its own: nothing was raised
                return ""
        path = path if path is not None else _transcript_of(session_id)
        if not path or not os.path.isfile(path):
            return ""
        rows, pending = [], None                    # [pre, first usage after it]
        with open(path, "rb") as fh:
            for raw in fh:
                if pending is None and b'"compact_boundary"' in raw:
                    try:
                        meta = json.loads(raw).get("compactMetadata") or {}
                        pending = [int(meta["preTokens"]), 0] if meta.get("trigger") == "auto" else None
                    except (ValueError, TypeError, KeyError, AttributeError):
                        pending = None
                elif pending is not None and b'"usage"' in raw:
                    try:
                        u = (json.loads(raw).get("message") or {}).get("usage") or {}
                        pending[1] = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                    except (ValueError, TypeError, AttributeError):
                        continue
                    if pending[1]:
                        rows.append(pending)
                        pending = None
        last = rows[-3:]
        expect = window - STALE_TRIGGER_MARGIN
        if len(last) < 3 or any(pre > expect - STALE_BELOW for pre, _ in last) or sum(pre - post for pre, post in last) / 3 >= STALE_HEADROOM:
            return ""
        pres = [pre // 1000 for pre, _ in last]
        return (f"ROLL OVER (the last 3 auto compactions fired at {pres}K but the cwd's autoCompactWindow {window // 1000}K means ~{expect // 1000}K: "
                "this process holds an older, smaller window and each compaction leaves under "
                f"{STALE_HEADROOM // 1000}K of room). Do not do this prompt's work here. " + _rollover_steps(seat, session_id))
    except Exception:
        return ""


MACHINE_PROMPT_TAGS = ("<task-notification", "<side-sessions-event", "<ci-monitor-event", "<cross-session-message",
                       "Another Claude session sent a message")
MACHINE_NOTE = re.compile(r'The session ".{0,160}" you started \(local_[\w-]+\) (?:finished|ended) a turn', re.S)


def machine_prompt(prompt: str) -> bool:
    """A turn nobody typed: a child's message, a task notification, or the app's note that a session you started ended a turn."""
    head = (prompt or "").lstrip()[:600]
    head = re.sub(r"^<system-reminder>\s*", "", head)
    if not (head.startswith(MACHINE_PROMPT_TAGS) or MACHINE_NOTE.match(head)):
        return False
    # 2026-12-08: the app puts a queued child note in front of the operator's own words. Anything left outside the
    # reminder blocks was typed, so the turn is the operator's (it was told "do not execute follow-up work" before).
    rest = re.sub(r"<system-reminder>.*?</system-reminder>", "", prompt or "", flags=re.S)
    rest = re.sub(r"<system-reminder>.*\Z", "", rest, flags=re.S).strip()   # a block cut off before its closing tag
    return not rest or rest.startswith(MACHINE_PROMPT_TAGS) or bool(MACHINE_NOTE.match(rest))


MACHINE_FAT_HINT = (" This prompt was not typed by the operator: answer it in one step, record the child's result path, do not "
                    "execute follow-up work in this chat, and batch further child results until the operator's next prompt or hand the follow-up to a lean station/subagent.")


def handoff_line(seat: str, session_id: str = "", context: int | None = None, over: int | None = None,
                 rollover: int | None = None, prompt: str = "") -> str:
    """operator 2026-11-14: the ai_darkhero main chat spent 17.4M in two days, 692 calls at 160K each, most of them tool calls.
    Once this conversation holds more than `live_wake.handoff_over_k` (K tokens, default 150, 0 = off) every prompt says so
    with the two existing ways out: a lean station for the execution, or AGC park and a new chat. Advisory, never blocks;
    f1s_waste.py counts what still ran here as `fat_exec`. "" below the line, unknown, or right after a compaction."""
    try:
        if over is None:
            import json as _json
            with open(os.path.join(HUB, "_registry", "run-until-done.json"), encoding="utf-8-sig") as fh:
                over = int(float((_json.load(fh).get("live_wake") or {}).get("handoff_over_k", HANDOFF_OVER_K)) * 1000)
    except (OSError, ValueError, TypeError, AttributeError):
        over = HANDOFF_OVER_K * 1000
    try:
        if context is None:
            import glob as _glob
            from pathlib import Path as _Path
            found = _glob.glob(os.path.join(CLAUDE_PROJECTS, "*", f"{session_id}.jsonl")) if session_id and session_id.replace("-", "").isalnum() else []
            if not found:
                return ""
            import f1s_live
            context = f1s_live.context_tokens(_Path(found[0]), settled=True)
    except Exception:
        return ""
    if rollover is None:
        try:
            with open(os.path.join(HUB, "_registry", "run-until-done.json"), encoding="utf-8-sig") as fh:
                live = json.load(fh).get("live_wake") or {}
            by_seat = live.get("rollover_over_k_by_seat") or {}      # a seat without a key keeps the fleet value
            rollover = int(float(by_seat.get(seat, live.get("rollover_over_k", ROLLOVER_OVER_K))) * 1000)
        except (OSError, ValueError, TypeError, AttributeError):
            rollover = ROLLOVER_OVER_K * 1000
    rolling = bool(rollover) and context > rollover       # a per-seat line under the FAT CHAT line still rolls over (over=0 = all off)
    if not over or (context <= over and not rolling):
        return ""
    if rolling:
        return (f"ROLL OVER {context // 1000}K > {rollover // 1000}K: this conversation holds {context // 1000}K; do not do this prompt's work here. "
                + _rollover_steps(seat, session_id))
    cwd = os.path.join(HUB, seat).replace(os.sep, "/")
    return (f"FAT CHAT {context // 1000}K > {over // 1000}K: every tool call here re-reads {context // 1000}K. Hand execution to the Agent tool (independent pieces = several Agent "
            f"calls in one message; only their reports come back) or to a lean "
            f"station (about 30K, one result row back): `python _skill/engines/f1s_station.py run --cwd {cwd} --tools Read,Grep,Glob,Bash,Edit,Write "
            f"--prompt-file <brief>`; or park (`python _skill/engines/goal_compact.py park {seat}`) and go on in a new chat. "
            "Keep decisions and the reply here." + (MACHINE_FAT_HINT if machine_prompt(prompt) else ""))


DELIVER_RECENT_S = 3 * 86400


def _handoff_over() -> int:
    try:
        with open(os.path.join(HUB, "_registry", "run-until-done.json"), encoding="utf-8-sig") as fh:
            return int(float((json.load(fh).get("live_wake") or {}).get("handoff_over_k", HANDOFF_OVER_K)) * 1000)
    except (OSError, ValueError, TypeError, AttributeError):
        return HANDOFF_OVER_K * 1000


def delivery_line(seat: str, over: int | None = None, now: float | None = None, sizes: dict | None = None) -> str:
    """Where a new order's prompt goes: nowhere, it is a file (2026-12-04). 2026-11-16 jci_taipei's `wake` was four orders
    the curator sent (send_message) into its 180-197K main chat, 143 calls at that size; the earlier version of this line
    picked a chat under `live_wake.handoff_over_k` or told the curator to start a new one. Both were a turn in a chat;
    now the line says the order is filed and a station tries it first. "" when `handoff_over_k` is 0."""
    over = _handoff_over() if over is None else over
    if not over:
        return ""
    # operator 2026-12-04 (D1): an order is a file; nothing is sent. Cross-session send_message turns were 23% of the
    # fleet's spend in the 9 h after a quota reset (the message body 0.16% of it: each message opens a turn in a chat that
    # already holds ~137K). `sizes`/`now` stay in the signature for callers; the transcripts are no longer scanned.
    return (f"DELIVER — FILE ONLY: the order is the file {_path(seat)}; do not send_message it and do not start a chat for it. "
            f"f1s_live gives it to a lean station first at any chat size, and anything the "
            "station hands back shows as one line at the seat's next typed prompt. Only a freeze order wakes a chat.")


def _injection(seat: str, session_id: str = "") -> str:
    """Context text for a session in `seat`: its open orders, or the curator's review queue. An order another
    conversation owns is one line (read it, do not answer it); the owner and unowned orders get the full text."""
    if out_of_scope(session_id):
        return ""
    if seat == curator():
        queue = review_queue()
        techniques = "\n".join(t for t in (_waiting_techniques(seat), archive_due(session_id), token_watch(), _fanout_line()) if t)
        unclaimed = _unclaimed_orders()
        if not queue:
            return "\n".join(t for t in (techniques, unclaimed) if t)
        rows = "; ".join(f"{s}#{o['n']} {review_flag(o, s)} {o['title']}" for s, o in queue[:6])
        owner = reviewer()
        if owner and session_id and session_id != owner:
            return "\n".join(t for t in (f"CURATOR REVIEW — {len(queue)} answered order(s) wait for the review chat "
                                         f"{owner[:8]} (woken for them); not this conversation's work.", techniques, unclaimed) if t)
        if owner and session_id == owner:
            return "\n".join(t for t in (f"CURATOR REVIEW — YOURS, act now without being asked: {len(queue)} answered order(s): "
                                         f"{rows}. Run `curator_orders.py review`, check each answer's evidence, then close "
                                         f"<seat> <n> [<n> ...] or reopen <seat> <n> --note TEXT in this turn, and report the "
                                         f"counts.", techniques, unclaimed) if t)
        return "\n".join(t for t in (f"CURATOR REVIEW — {len(queue)} answered order(s): {rows}. `curator_orders.py review` "
                                     f"prints each answer's evidence and note; then close <seat> <n> [<n> ...] or "
                                     f"reopen <seat> <n> --note TEXT.", techniques, unclaimed) if t)
    mains = _mains()
    orders = [o for o in open_orders(seat) if not routed_elsewhere(seat, o, session_id, mains)]
    kids = archive_due(session_id, own=True)
    if not orders:
        return kids
    lines = [f"CURATOR ORDERS — {curator()}（F1S 校正令）優先於本 cwd 自己的決定；紅線與 operator 本人指令仍在其上。"
             "每一令就是完整提示詞：直接開始執行，不等 operator 開口，先處理，再做其他事："]
    for o in orders:
        extra = "".join(f" [{k}: {', '.join(o[k])}]" for k in ("freeze", "forbid") if o.get(k))
        if owned_by_other(o, session_id):
            lines.append(f"#{o['n']} {o['title']}: 由對話 {owner_of(o)[:8]} 負責中，本對話讀過即可，不要 answer、不要停工"
                         f"（例外：負責對話靜默滿 {HANDOVER_AFTER_S // 3600} 小時且你手上已有完成證據，answer --evidence 即接手）{extra}")
        else:
            lines.append(f"#{o['n']} {o['title']}: {order_text(o)}{extra}")
    lines.append(f"回報: python {HUB}/_skill/engines/curator_orders.py answer {seat} <n> --evidence <commit:SHA 或既有的程式／測試檔路徑；不要為了回報新開檔> "
                 f"[--note \"計數前後、留下什麼\"] "
                 f"| --cannot \"<原因>\"（answer 的對話成為該令的負責對話；接手前先 claim {seat} <n>，已有負責對話就不要接）。"
                 "交給別的對話（如 Fable）時，交付物是檔案列（依 item id 冪等、寫前讀回）；send_message 只是通知，"
                 "回 undelivered/queued 是排隊不是遺失，不要重送")
    return "\n".join(lines + ([kids] if kids else []))


def _brief(orders: list[dict]) -> list[dict]:
    """What a listing needs: every active order and the closed count. 11-02: `list` printed 311 KB per call, 110 calls in 3 days."""
    rows = [{"n": o.get("n"), "status": o.get("status"), "title": o.get("title"), "owner": (owner_of(o) or "")[:8],
             "evidence": (o.get("answer") or {}).get("evidence") or [], "reason": (o.get("answer") or {}).get("reason") or ""}
            for o in orders if o.get("status") in ACTIVE]
    closed = len(orders) - len(rows)
    return rows + ([{"closed": closed}] if closed else [])


ARTICLE_LANE_TITLE = "F1S｜文章線"


def article_lane(sessions_dir=None, alive=None, app_dir=None) -> str:
    """Session id of the curator's live standing article chat, "" when none (operator 2026-11-14 main-chat-division;
    2026-11-20 「是不是少開了一個子對話來讀對應的文章跟做筆記」: it had been archived and nothing reopened it)."""
    if sessions_dir and app_dir is None:
        app_dir = ""                                       # a caller-given store (tests) is not mixed with the real app's
    sessions_dir = sessions_dir or os.path.join(os.path.expanduser("~"), ".claude", "sessions")
    if alive is None:
        try:
            import psutil
            alive = psutil.pid_exists
        except ImportError:
            alive = lambda pid: True  # noqa: E731
    try:
        names = os.listdir(sessions_dir)
    except OSError:
        names = []
    for name in names:
        try:
            with open(os.path.join(sessions_dir, name), encoding="utf-8") as fh:
                o = json.load(fh)
        except (OSError, ValueError):
            continue
        if "文章線" in str(o.get("name") or "") and o.get("pid") and alive(int(o["pid"])):
            return str(o.get("hostSessionId") or o.get("sessionId") or "")
    return _app_article_lane(app_dir)


def _app_article_lane(app_dir=None) -> str:
    """An idle desktop lane whose CLI process exited is still the lane: the app restarts it on the next send_message.
    2026-11-22: a pid-only check called it MISSING in 16 curator wakes in a day, and each one flipped the curator's
    contract. Only an unarchived app record titled 文章線 counts."""
    if app_dir == "":
        return ""
    app_dir = app_dir or os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "Claude", "claude-code-sessions")
    import glob as _glob
    best = ("", "")
    for p in _glob.glob(os.path.join(app_dir, "*", "*", "local_*.json")):
        try:
            with open(p, encoding="utf-8") as fh:
                o = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(o, dict) or "文章線" not in str(o.get("title") or "") or o.get("isArchived"):
            continue
        stamp = str(o.get("lastActivityAt") or "")
        if stamp >= best[1]:
            best = (os.path.splitext(os.path.basename(p))[0], stamp)
    return best[0]


def article_lane_line(lane: str | None = None) -> str:
    """Where article work goes from the curator's main chat: forward to the lane, or start it when it is gone."""
    lane = article_lane() if lane is None else lane
    if lane:
        return f"ARTICLE LANE — article relay and technique rows belong to {lane} ({ARTICLE_LANE_TITLE}): send_message them there, do not work them here."
    return (f"ARTICLE LANE — no live {ARTICLE_LANE_TITLE} chat, and none is opened (operator 2026-11-26: no extra session "
            "windows for articles): run the waiting articles in this chat through an Agent subagent (Sonnet) that writes their notes "
            "(f1s_vault.py) and closes the technique rows (f1s_apply.py list --seat ai_darkhero); its progress shows in the task list of this chat, never a side pane.")


def _waiting_techniques(seat: str) -> str:
    """f1s_apply orders every other seat; the curator's own rows have no order to arrive in, so they are named here."""
    try:
        import f1s_apply     # the ledger is a base file plus a journal: read_ledger sees both
        rows = f1s_apply.read_ledger(TECHNIQUES).get("techniques", {}).values()
    except (OSError, ValueError, AttributeError, ImportError):
        return ""
    waiting = sum(1 for r in rows if r.get("seat") == seat and r.get("status") == "new" and not r.get("held"))
    if not waiting:
        return ""
    return (f"ARTICLE TECHNIQUES — {waiting} waiting for this seat: f1s_apply.py list --seat {seat}, apply and measure the worthwhile ones, "
            "f1s_apply.py close <id> applied|covered --evidence <path> or rejected --note <why>; an opinion with nothing to take apart: nouse --note <why> (not handed on)."
            + ("\n" + article_lane_line() if seat == curator() else ""))


def _fanout_line() -> str:
    """A completed F1S fan-out the curator has not reported yet (f1s_fanout.py); empty when none or on any error."""
    lines = []
    for name in ("f1s_fanout", "f1s_reuse", "f1s_posture", "f1s_watch", "rlz_chain"):  # one line each: fan-out due, reuse ledger, night queue, HubClock/tray RED, RLZ relay
        try:
            lines.append(__import__(name).curator_line())
        except Exception:  # noqa: BLE001
            pass
    return chr(10).join(x for x in lines if x)


def _station_login_dead(ledger: str | None = None) -> str:
    """The newest station run died on the CLI's login (f1s_station writes the CLI's words to `why`): no station can take
    any order until the operator signs the CLI in again. 2026-12-04: every station run failed at cost 0 for an hour
    and nothing said why. '' when the last run was fine, the ledger is missing, or the reason is anything else."""
    try:
        with open(ledger or os.path.join(REGISTRY, "f1s-station.jsonl"), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 8192))
            last = json.loads(fh.read().decode("utf-8", "replace").strip().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        return ""
    why = str(last.get("why") or "")
    if last.get("error") and "authenticate" in why.lower():
        return (f"STATION LOGIN EXPIRED — since {last.get('ts')} every lean station dies before its first turn ({why[:90]}). "
                "Open `claude auth login --claudeai` in the operator's terminal tab (the one allowed popup) and poll "
                "`claude auth status`; until then station orders wait.")
    return ""


def _unclaimed_orders() -> str:
    """An order waits for a chat in its seat, and a seat with no open chat never takes it (11-02: ai_network, ai_demo,
    ai_career, sdnext_a770 sat unowned). Engines cannot open a conversation, so the curator is told. An owned order whose
    owner stopped writing is the same wait with a lock on it (ai_metadata #14/#15 2026-11-10: owner silent, seat chat skipped it)."""
    rows, stale = [], []
    for seat in _seats_with_orders():
        for o in open_orders(seat):
            try:
                age = time.time() - time.mktime(time.strptime(o.get("issued_at", ""), "%Y-%m-%dT%H:%M:%S"))
            except (TypeError, ValueError):
                continue
            # a lean station takes a routine/station order (station_unheard / f1s_live.station_route): sending it into a
            # main chat was the 310K-per-turn waste measured 2026-12-04, so the curator is not told to
            lean = ((o.get("routine") is True or o.get("station") is True) and not o.get("reopened_at")
                    and int((o.get("station_failures") or {}).get("count") or 0) < STATION_FAIL_MAX)
            if not owner_of(o) and age > UNCLAIMED_AFTER_S and lean:
                continue
            if not owner_of(o) and age > UNCLAIMED_AFTER_S:
                rows.append(f"{seat}#{o['n']} {o['title']}")
            elif owner_of(o) and _claim_silent_s(o) > STALE_OWNER_AFTER_S:
                stale.append(f"{seat}#{o['n']} owner {owner_of(o)[:8]}")
    lines = [x for x in [_station_login_dead()] if x]
    if rows:
        lines.append(f"UNCLAIMED ORDERS — {len(rows)} open with no conversation: {'; '.join(rows[:6])}. An order is a file, not a message: give each to a lean station "
                     "(`f1s_station.py order --seat <seat> --cwd <hub>/<seat> --n <n>`), or measure and close them yourself. "
                     "Never send_message it, never start a chat for it, never a session card that waits for a click.")
    if stale:
        lines.append(f"STALE CLAIMS — {len(stale)} open order(s) whose owning conversation wrote nothing for "
                     f"{STALE_OWNER_AFTER_S // 3600}h+: {'; '.join(stale[:6])}. list_sessions first (host_gone is not dead); "
                     "if the owner is not running, curator_orders.py claim <seat> <n> --release; the order then shows at that seat's next prompt (no send_message).")
    return "\n".join(lines)


def nudge_unclaimed(now: float | None = None, every_s: float = UNCLAIMED_AFTER_S) -> list[str]:
    """Wake the seat's own chats for an order nobody took (operator 2026-11-27 「令沒人接就自動叫醒陽」). Stamps `wake_at`
    on each open order unowned past UNCLAIMED_AFTER_S or whose owner wrote nothing for STALE_OWNER_AFTER_S, again at most every `every_s`: the stamp changes that order's
    key in f1s_live.order_index, so every idle waiter of the seat wakes on it (the yang claims; a yin forwards by the
    Stop hook's route rule). A file write only when a stamp is due, so the event watch that runs this cannot loop."""
    now = time.time() if now is None else now
    woke = []
    for seat in _seats_with_orders():
        doc, changed = load(seat), False
        for o in doc["orders"]:
            if o.get("status") != "open" or (owner_of(o) and _claim_silent_s(o, now) <= STALE_OWNER_AFTER_S):
                continue                                    # owned and the owner still writes: nothing to wake
            try:
                age = now - time.mktime(time.strptime(o.get("issued_at", ""), "%Y-%m-%dT%H:%M:%S"))
                last = time.mktime(time.strptime(o["wake_at"], "%Y-%m-%dT%H:%M:%S")) if o.get("wake_at") else 0.0
            except (TypeError, ValueError):
                continue
            wakes = int(o.get("wakes") or 0)
            if wakes >= NUDGE_MAX:
                continue                                    # 2026-11-28 token audit: sdnext_a770#34 woke 7x hourly for
                                                            # nothing; past NUDGE_MAX the order waits for a prompt/curator
            if (owner_of(o) or age > UNCLAIMED_AFTER_S) and now - last >= every_s * (2 ** wakes):   # backoff 1,2,4,8 h
                if owner_of(o):
                    # 11-27 ai_career#95 / jci_taipei#121: the woken chats read "owned by 3b33ccae, not mine" and ended
                    # with 沒有下一步 while that owner was long gone. Drop the silent claim so the wake lands on a free order.
                    o["released_silent"] = {"session": owner_of(o), "at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))}
                    o.pop("owner", None)
                o["wake_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))
                o["wakes"] = int(o.get("wakes") or 0) + 1
                woke.append(f"{seat}#{o['n']}")
                changed = True
        if changed:
            _save(seat, doc)
    return woke


def _listdir(path: str) -> list[str]:
    try:
        return os.listdir(path)
    except OSError:
        return []


def waiting_seats() -> set[str]:
    """Seats with at least one idle conversation whose f1s_live waiter is waiting: only those hear a wake_at stamp.
    11-27: ai_network had 13 conversations and none waiting, so its silent-owned #54 woke nobody."""
    out = set()
    root = os.path.join(REGISTRY, "fames-hot")
    for f in _listdir(root):
        if f.startswith("wait-") and f.endswith(".json"):
            try:
                with open(os.path.join(root, f), encoding="utf-8") as fh:
                    w = json.load(fh)
            except (OSError, ValueError):
                continue
            if isinstance(w, dict) and w.get("state") == "waiting" and not w.get("ended") and w.get("seat"):
                out.add(str(w["seat"]))
    return out


STATION_FAIL_MAX = 2
STATION_EVERY_S = 3600


def station_unheard(woke: list[str], now: float, spawn, waiting: set[str] | None = None) -> str | None:
    """A woken order in a seat where nobody waits goes to one lean station (f1s_live.spawn_station), at most one per call
    (heavy starts repel, `_skill/engines/spacing.py`) and per order every STATION_EVERY_S, never after STATION_FAIL_MAX
    station failures. Returns "seat#n" handed, or None."""
    waiting = waiting_seats() if waiting is None else waiting
    for key in woke:
        seat, _, n = key.rpartition("#")
        if seat in waiting or not os.path.isdir(os.path.join(HUB, seat)):
            continue
        doc = load(seat)
        o = next((x for x in doc["orders"] if str(x.get("n")) == n and x.get("status") == "open"), None)
        if o is None or int((o.get("station_failures") or {}).get("count") or 0) >= STATION_FAIL_MAX:
            continue
        try:
            last = time.mktime(time.strptime(o["station_at"], "%Y-%m-%dT%H:%M:%S")) if o.get("station_at") else 0.0
        except (TypeError, ValueError):
            last = 0.0
        if now - last < STATION_EVERY_S:
            continue
        o["station_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))
        _save(seat, doc)
        owner = owner_of(o)
        if owner:                                           # the silent owner's lock goes first, or the station cannot claim
            try:
                claim(seat, int(o["n"]), release=True, cwd=os.path.join(HUB, seat), session=owner)
            except (ValueError, PermissionError, KeyError):
                continue
        spawn(seat, os.path.join(HUB, seat), int(o["n"]))
        return key
    return None


def _claim_silent_s(order: dict, now: float | None = None) -> float:
    """How long the owner of this claim has been silent. A station- owner has no transcript (2026-11-17: ai_trader#145 was
    named stale seconds after a station took it), so the age of its claim decides; an unreadable claim time is not stale."""
    owner = owner_of(order)
    if not owner.startswith(STATION_SESSION):
        return _owner_silent_s(owner, now)
    try:
        claimed = time.mktime(time.strptime(str((order.get("owner") or {}).get("at")), "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError):
        return 0.0
    return max(0.0, (time.time() if now is None else now) - claimed)


def _owner_silent_s(session_id: str, now: float | None = None) -> float:
    """Seconds since the owner's transcript was last written; 0 when unknown (no projects dir), so nothing is called stale
    on a host that cannot see transcripts. A missing transcript under a readable projects dir counts as silent forever."""
    now = now if now is not None else time.time()
    try:
        dirs = os.listdir(CLAUDE_PROJECTS)
    except OSError:
        return 0.0
    newest = None
    short = len(session_id) < 36 and session_id.replace("-", "").isalnum()   # claims keep an 8-char prefix (11-27: read as silent forever)
    for d in dirs:
        paths = ([os.path.join(CLAUDE_PROJECTS, d, f) for f in _listdir(os.path.join(CLAUDE_PROJECTS, d)) if f.startswith(session_id) and f.endswith(".jsonl")]
                 if short else [os.path.join(CLAUDE_PROJECTS, d, f"{session_id}.jsonl")])
        for path in paths:
            try:
                m = os.path.getmtime(path)
            except OSError:
                continue
            newest = m if newest is None else max(newest, m)
    return float("inf") if newest is None else max(0.0, now - newest)


def _judged_by_control_loop() -> set[tuple[str, int]]:
    """(seat, n) f1s_control still owns: it closes or reopens them from the re-measured number, days after the answer."""
    try:
        with open(CONTROL_STATE, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return set()
    if not doc.get("enabled"):
        return set()
    return {(s, t["order"]) for s, t in (doc.get("seats") or {}).items() if t.get("order")}


def review_queue() -> list[tuple[str, dict]]:
    judged = _judged_by_control_loop()
    return [(s, o) for s in _seats_with_orders() for o in load(s)["orders"]
            if o.get("status") in ("done", "cannot") and (s, o.get("n")) not in judged]


def review_flag(order: dict, seat: str = "") -> str:
    """What the curator has to judge in an answered order: `cannot` (a reason, no evidence), `reopened` (sent back before),
    `stale` (no evidence newer than the order), else `fresh`."""
    if order.get("status") == "cannot":
        return "cannot"
    if order.get("reopened_at"):
        return "reopened"
    return "fresh" if _evidence_fresh(order, seat) else "stale"


def wake_queue(batch: int = REVIEW_BATCH, hours: float = REVIEW_BATCH_H, now: float | None = None) -> list[tuple[str, dict]]:
    """The review queue when it is worth waking an idle curator chat, else []. Every answer used to wake it within 2 minutes
    (90 answers in 4 days, 0.16M each) and 2 of 86 answers with evidence were reopened (2026-11-14): an answer with fresh
    evidence now waits for the next prompt, until `batch` of them wait or the oldest has waited `hours`. `cannot`, `stale`
    and `reopened` answers wake at once. batch 0 = every answer wakes, as before."""
    queue = review_queue()
    if not queue or not batch:
        return queue
    now = time.time() if now is None else now
    waited = []
    for seat, order in queue:
        if review_flag(order, seat) != "fresh":
            return queue
        try:
            waited.append(now - time.mktime(time.strptime((order.get("answer") or {}).get("at") or "", "%Y-%m-%dT%H:%M:%S")))
        except ValueError:
            return queue
    return queue if len(queue) >= batch or max(waited) >= hours * 3600 else []


def review_table() -> list[str]:
    """One line per answered order with what the review needs (flag, evidence, the seat's note), so the curator reads the
    queue in one call instead of a `list` per seat."""
    rows = []
    for seat, order in review_queue():
        ans = order.get("answer") or {}
        evid = ", ".join(p if p.startswith(COMMIT) else os.path.basename(p) for p in ans.get("evidence") or ()) or "-"
        rows.append(f"{seat}#{order['n']} {review_flag(order, seat)} | {order.get('title', '')[:60]} | {evid[:80]} | "
                    f"{' '.join((ans.get('reason') or '').split())[:160]}")
    return rows


def _active() -> list[tuple[str, dict]]:
    return [(s, o) for s in _seats_with_orders() for o in load(s)["orders"] if o.get("status") in ACTIVE]


def frozen_hits(committer: str, paths) -> list[dict]:
    """Hub-relative paths an active order froze; the curator's own commits are never refused."""
    if committer == curator():
        return []
    hits = []
    for seat, order in _active():
        for pat in order.get("freeze") or []:
            for p in paths:
                if p == pat or p.startswith(pat.rstrip("/") + "/") or fnmatch.fnmatch(p, pat):
                    hits.append({"seat": seat, "n": order["n"], "path": p, "pattern": pat})
    return hits


def active_forbids() -> list[dict]:
    return [{"seat": s, "n": o["n"], "pattern": p, "title": o["title"]}
            for s, o in _active() for p in (o.get("forbid") or [])]


def forbid_match(name: str, cmdline: str, forbids: list[dict]) -> dict | None:
    low_name = (name or "").lower()
    if any(p in low_name for p in PROTECTED):
        return None
    low = (cmdline or "").lower()
    return next((f for f in forbids if f["pattern"].lower() in low), None)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("issue")
    s.add_argument("seat")
    s.add_argument("--title", required=True)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--do")
    g.add_argument("--prompt-file", help="the complete prompt, read as UTF-8 (argv mangles non-ASCII on Windows)")
    s.add_argument("--freeze", action="append", default=[])
    s.add_argument("--forbid", action="append", default=[])
    s.add_argument("--station", action="store_true", help="an unowned one may go to a lean station; still reviewed")
    s = sub.add_parser("list")
    s.add_argument("seat", nargs="?")
    s.add_argument("--full", action="store_true", help="every field of every order, closed ones too")
    s = sub.add_parser("show", help="one order, every field (ai_theater 2026-11-28: chats guessed this name and failed)")
    s.add_argument("seat")
    s.add_argument("n", type=int)
    s = sub.add_parser("deliver")
    s.add_argument("seat")
    s.add_argument("n", type=int)
    s.add_argument("--session", required=True, help="the seat's main conversation id the order was sent to")
    s = sub.add_parser("answer")
    s.add_argument("seat")
    s.add_argument("n", type=int)
    g = s.add_mutually_exclusive_group()
    g.add_argument("--evidence", nargs="+")
    g.add_argument("--cannot")
    s.add_argument("--note", default="", help="with --evidence: before -> after counts, commit, what was left and why; alone: a one-line answer")
    s = sub.add_parser("claim")
    s.add_argument("seat")
    s.add_argument("n", type=int)
    s.add_argument("--release", action="store_true")
    s.add_argument("--session", default=None, help="conversation id (default: CLAUDE_CODE_SESSION_ID)")
    s = sub.add_parser("reopen")
    s.add_argument("seat")
    s.add_argument("n", type=int)
    s.add_argument("--note", required=True)
    s = sub.add_parser("close")
    s.add_argument("seat")
    s.add_argument("n", type=int, nargs="+")
    s = sub.add_parser("review")
    s.add_argument("--take", action="store_true", help="this conversation owns the review queue from now on")
    s.add_argument("--session", default=None)
    s = sub.add_parser("rollover-brief", help="park the seat and print the hand-over prompt for a new conversation")
    s.add_argument("--seat", required=True)
    s.add_argument("--session", default="")
    s.add_argument("--no-park", action="store_true")
    s.add_argument("--arm", action="store_true", help="record it for clear_session(self): SessionStart and the idle waiter deliver it")
    for flag, help_ in (("--verified", "a fact checked this conversation (repeat)"), ("--hypothesis", "an unchecked guess (repeat)"),
                        ("--dead-end", "an approach that failed (repeat)"), ("--next", "the next exact command")):
        s.add_argument(flag, action="append", default=[], help=help_)
    a = ap.parse_args(argv)
    if a.cmd == "rollover-brief":
        card = {"verified": a.verified, "hypotheses": a.hypothesis, "dead_ends": a.dead_end, "next": a.next}
        text = rollover_brief(a.seat, a.session, park=not a.no_park, arm=a.arm, card=card)
        try:
            print(text)
        except UnicodeEncodeError:
            sys.stdout.write(text.encode(sys.stdout.encoding or "utf-8", "backslashreplace").decode(sys.stdout.encoding or "utf-8") + "\n")
        return 0
    if a.cmd == "review" and a.take:
        print(json.dumps(take_review(_session_id(a.session)), ensure_ascii=False))
        return 0
    if a.cmd == "review":
        print("\n".join(review_table()) or "review queue empty")
        return 0
    try:
        if a.cmd == "issue":
            out = issue(a.seat, a.title, a.do if a.do is not None else open(a.prompt_file, encoding="utf-8-sig").read(), a.freeze, a.forbid, station=a.station)
        elif a.cmd == "deliver":
            out = deliver(a.seat, a.n, a.session)

        elif a.cmd == "list":
            seats = [a.seat] if a.seat else _seats_with_orders()
            out = {s: load(s)["orders"] if a.full else _brief(load(s)["orders"]) for s in seats}
        elif a.cmd == "show":
            out = next((o for o in load(a.seat)["orders"] if o.get("n") == a.n), {"error": f"no order {a.seat}#{a.n}"})
        elif a.cmd == "answer":
            out = answer(a.seat, a.n, a.evidence or (), a.cannot or "", note=a.note)
        elif a.cmd == "claim":
            out = claim(a.seat, a.n, release=a.release, session=a.session)
        elif a.cmd == "reopen":
            out = reopen(a.seat, a.n, a.note)
        else:
            out = [{k: close(a.seat, n).get(k) for k in ("n", "status", "title")} for n in a.n]
            out = out[0] if len(out) == 1 else out
    except (PermissionError, ValueError) as exc:
        print(f"refused: {exc}")
        return 2
    if a.cmd != "show" and isinstance(out, dict) and "do" in out:      # the seat already holds the order's text; this line only confirms the step
        out = {k: out.get(k) for k in ("n", "status", "title")}
    print(json.dumps(out, ensure_ascii=False, indent=None if a.cmd == "list" else 2))
    if a.cmd == "issue" and (line := delivery_line(a.seat)):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
