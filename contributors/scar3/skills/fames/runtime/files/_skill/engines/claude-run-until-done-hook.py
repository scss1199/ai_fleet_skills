#!/usr/bin/env python3
"""claude-run-until-done-hook.py — Claude Code `Stop` hook (operator 2026-10-10, armed 2026-10-11).

Operator: 「現在一直跑到沒有下一步為止 一直按tab建議有夠智障」. Conversations run at
medium/high effort end their turn with "next step is X" and leave the operator to press
the suggested follow-up. This hook reads the reply that is about to end the turn and,
when its closing part still names a pending next step or offers to do more, answers
`{"decision": "block", "reason": ...}` so the model keeps going in the same turn.

It is the ONE operator-authorized exception to T1 `f1s` (F1S = FAMES 一套系統; "no hook blocks
Stop"); see rule `run-until-no-next-step` in _registry/rules-blueprint.json.
Since 2026-10-24 (T1 `f1s-governs`) it also keeps a seat's turn going while the curator's correction order for
that seat is open (_skill/engines/curator_orders.py), 「沒有下一步」 included; only 「需要你決定」 ends it first.

Guard rails (all fail open — any error, missing file or unreadable transcript = exit 0,
no output, the turn ends normally):
  * `Stop` only, never `SubagentStop`.
  * Bounded: at most `max_blocks_per_turn` pushes per user prompt (default 2) and
    `max_blocks_per_session` per session (default 12), tracked in
    _registry/run-until-done/<session_id>.json.
  * Escape phrases (「沒有下一步」, 「需要你決定」, "nothing actionable", ...) always let the
    turn end, so the model can stop for a real operator decision.
  * Kill switch: `"enabled": false` in _registry/run-until-done.json.
  * Spawns nothing; the launcher is the hub's pythonw fail-open wrapper (zero foreground).

Evidence: every decision is appended to _registry/run-until-done/log.jsonl.
"""
from __future__ import annotations

import json
import os
import re
import sys

if __name__ == "__main__":  # hook_deadline: answer before the harness timeout (operator 2026-11-28)
    try:
        import importlib.util as _hd_u
        _hd = sys.modules.get("hook_deadline")
        if _hd is None:
            _hd_s = _hd_u.spec_from_file_location("hook_deadline", "C:/ai_workspace/_skill/engines/hook_deadline.py")
            _hd = _hd_u.module_from_spec(_hd_s)
            sys.modules["hook_deadline"] = _hd
            _hd_s.loader.exec_module(_hd)
        _hd.arm(7.0)
    except Exception:
        pass

import time
from pathlib import Path

HUB = Path(os.environ.get("AI_WORKSPACE") or r"C:\ai_workspace")
CONFIG = HUB / "_registry" / "run-until-done.json"
STATE_DIR = HUB / "_registry" / "run-until-done"
CLAUDE_PROJECTS_ROOT = Path.home() / ".claude" / "projects"
TAIL_BYTES = 4 * 1024 * 1024      # how much of the transcript tail to scan
TAIL_CHARS = 1800                 # judge only the closing part of the reply
STANDING_REASONS = ("pinned_unshipped:", "curator_orders:", "unattended_capture:")  # same state every turn until acted on
MAX_ROWS = 400                    # rows walked backwards before giving up

DEFAULTS = {
    "enabled": True,
    "max_blocks_per_turn": 2,
    "max_blocks_per_session": 12,
    # The closing part of the reply still hands a step back to the operator.
    "pending_patterns": [
        r"下一步",
        r"接下來(?:我|會|再|可以|就)",
        r"之後(?:我|再|會)",
        r"稍後(?:我|再|會|檢查|確認)",
        r"等(?:它|他|其|排程|跑|結果|完成|結束|回來|下次)[^。\n]{0,20}(?:再|後|就)",
        # (?!的): 「只在通話時才跑的程式」 is a noun phrase, not a deferred step (2026-10-23 false positive).
        r"(?:再|才)(?:檢查|確認|驗證|回報|繼續|看|跑)(?!的)",
        r"我(?:會|將)(?:在|於|等|再)",
        r"待(?:完成|確認|驗證|跑完)",
        r"(?:要不要|需不需要|需要|是否要|是否需要|可以)我(?:來|幫|先|再|繼續|接著)?",
        r"如果你(?:要|想|需要|同意|確認)",
        r"你(?:可以|再|決定後)(?:告訴|跟)我",
        r"\bnext steps?\b",
        r"\bI(?:'ll| will| can| could) (?:check|verify|continue|follow|wait|re-?run|come back|look|do|run)\b",
        r"\bonce (?:it|that|the \w+) (?:finishes|completes|is done|lands|returns)\b",
        r"\bthen I(?:'ll| will)\b",
        r"\bafter (?:it|that|the (?:run|job|task)) (?:finishes|completes|ends)\b",
        r"\b(?:want|would you like) me to\b",
        r"\b(?:shall|should|can|could) I\b",
        r"\blet me know\b",
        r"\bif you(?:'d like| want| prefer| confirm)\b",
        r"\bready (?:to|when you)\b",
    ],
    # The reply explicitly closed the task or stopped for a decision only the operator can make.
    "done_patterns": [
        r"沒有下一步",
        r"無下一步",
        r"已?無(?:可做|可執行|其他|剩餘)[^。\n]{0,6}(?:步驟|動作|下一步)",
        r"需要你(?:決定|授權|親自|手動|確認|選)",
        r"需要 ?operator ?(?:決定|授權|親自|手動|確認)",
        r"(?:由|等)(?:你|operator)(?:決定|授權|親手|親自)",
        r"只能由你",
        r"你的決定",
        r"\bnothing (?:left|actionable|further|more|else) (?:to do|remains|is left)?",
        r"\bno (?:next|further|remaining) (?:step|steps|action|actions)\b",
        r"\bno further action\b",
        r"\b(?:needs|requires|is) (?:your|the operator'?s?) (?:decision|authorit|approval|call)",
        r"\bblocked on (?:you|the operator)\b",
        r"\byour (?:decision|call)\b",
    ],
}

REASON = (
    "run-until-done (operator standing rule run-until-no-next-step, 2026-10-10: "
    "「一直跑到沒有下一步為止」): the reply that was about to end this turn still names a "
    "pending next step or offers to do more{matched}. Do it NOW, in this same turn: start "
    "the background waiter, verify the result, act on it, and keep going until nothing "
    "actionable is left. Never hand \"next step is X\" back to the operator to press. "
    "End the turn only when (a) nothing actionable remains — then say so plainly with the "
    "words 「沒有下一步」 — or (b) the only remaining step needs the operator's own authority "
    "or would destroy data — then state it on one line beginning 「需要你決定：」 and stop. "
    "Write only what is new since the blocked reply (it is already on screen): the step's result "
    "and the closing line, never the report again. (push {n}/{cap} for this prompt)"
)


REASON_PINNED = (
    "run-until-done / F1S 當下閉環: this session edited FAMES-release-pinned file(s) {paths} and they still differ "
    "from the shipped runtime, so fames-converge and fleet-skill-pulse go red for the whole fleet until they ship "
    "(2026-10-18: one unshipped f1s_audit.py edit kept them red 8 h). Before ending the turn, run the tests that "
    "cover the change and ship it now: {command} -- or, if the edit was wrong, restore the file to the shipped "
    "bytes. Only an operator-only decision (one line 「需要你決定：」) may end the turn first. (push {n}/{cap})"
)
REASON_ORDERS = (
    "run-until-done / F1S governs this cwd (T1 f1s-governs): the curator's correction order(s) {orders} for seat "
    "{seat} are still open. They outrank this seat's own plan; red lines and the operator's own words here stay "
    "above them. Before ending the turn, do the order and answer it: {command} <n> --evidence <path>, or "
    "--cannot \"<reason>\" when a red line or the operator's instruction here forbids it, or --cannot \"not yet: "
    "<missing prerequisite>, <date>\" when it cannot be done yet (a claim alone keeps it open and pushes every Stop; "
    "the curator reopens it when the prerequisite exists). Your role is never the reason: 對話分三層（operator 2026-12-12，f1s_tiers.py）：主對話 Fable 統整、子對話 Opus、孫對話 Sonnet，子／孫完成即封存；令由收到的對話自己 claim 自己做，短平行用本對話的 Agent 子代理，需要自己脈絡的獨立任務才 start_session 開下一層子對話，不另開陰／陽常駐對話；陰的判決本來就是 f1s_yinyang.py tick 機械跑；方向取捨（停或改目標）量測後自己選一條，丟掉的選項寫一句理由. (push {n}/{cap})"
)
REASON_CAPTURE = (
    "run-until-done / live capture (operator 2026-10-24: a Google Meet caption scraper in a background tab stalled at "
    "12:03 and nobody saw it until the meeting ended 55 min later): this reply leaves a capture running unattended "
    "(matched: {matched!r}) and nothing watches it. Before ending the turn: 1) for anything that cannot be redone, run "
    "a second, independent capture (e.g. the local audio recorder) and read back that its file grows; 2) register the "
    "watch so the idle waiter wakes you the moment it stalls: python C:\\ai_workspace\\_skill\\engines\\f1s_live.py "
    "capture add --name <name> --file <file that grows> --stale-s 90 --check-every-s 300 --hours <h>; 3) tell the "
    "operator what is watched and how. When it ends: f1s_live.py capture done --name <name>. (push {n}/{cap})"
)
# A capture noun and a still-running phrase on one line of the closing reply: 「字幕側錄會一直跑到結束，你們不用做任何事」.
CAPTURE_NOUN = re.compile(r"(?i)錄音|錄影|側錄|字幕|擷取|錄製|會議|直播|串流|record|captur|stream|transcri|meeting")
CAPTURE_ONGOING = re.compile(
    r"(?i)會一直|一直(?:跑|錄|記|在)|持續(?:中|在|側錄|錄|擷取|記錄|跑)|繼續(?:跑|錄|記|側錄)|(?:跑|錄|記)到(?:會議)?結束|"
    r"不用做任何事|放著(?:跑|錄)|還在(?:跑|錄|進行)|進行中|"
    r"\bkeeps?\s+(?:recording|capturing|running)|\bwill\s+keep\s+(?:recording|capturing|running)|"
    r"\buntil\s+(?:it|the\s+meeting|the\s+stream)\s+ends\b|\bis\s+(?:still\s+)?(?:recording|capturing)\b"
)


QUOTED = re.compile(r"「[^」\n]*」|“[^”\n]*”|\"[^\"\n]*\"|`[^`\n]*`")


def _unattended_capture(text: str, session_id: str) -> str | None:
    """The phrase that leaves a capture running, when this conversation registered no capture watch; None otherwise.
    Quoted text is not this reply's own claim: the report on the 2026-10-24 incident quoted 「會一直跑到結束」 and was
    blocked for it."""
    for line in text[-TAIL_CHARS:].splitlines():
        line = QUOTED.sub("", line)
        hit = CAPTURE_ONGOING.search(line)
        if not hit or not CAPTURE_NOUN.search(line):
            continue
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import f1s_live
            if f1s_live.active_captures(session_id):
                return None
        except Exception:  # noqa: BLE001 - fail open: a broken watch store never blocks a turn
            return None
        return hit.group(0)
    return None


# 「需要你決定」 asked about who does the work or which way to go is the chats' own job, not the operator's
# (operator 2026-11-27: ai_photo's yin answered RLZ #71 cannot 「本對話是 yin 審查者」 and asked 「由誰接 RLZ #71，yang 或
# 另派執行對話？」; 7 seat chats sat idle on such lines). Lines naming operator-only authority stay decisions.
ROUTING_LINE = re.compile(r"(?:需要你(?:決定|授權)|需要 ?operator ?決定)[^\n]*", re.IGNORECASE)
ROUTING_WORDS = re.compile(r"誰|哪個|哪一個|yang|yin|陽|陰|接手|另派|改派|派給|take over|stand down|執行對話|rollout|"
                           r"改寫目標|要停止|還是改|是否繼續|要不要繼續|哪條|which", re.IGNORECASE)
OPERATOR_ONLY = re.compile(r"密碼|password|登入|sign.?in|2FA|驗證碼|OTP|付款|付費|花錢|購買|刷卡|錢|刪除|永久|金鑰|secret|"
                           r"token|cookie|OAuth|TWNIC|NS |DNS|A770|簽|寄出|發送|公開|發布|上架|帳號|本人|實體|手機|"
                           r"重開機|reboot|BIOS|電源", re.IGNORECASE)
REASON_ROUTING = (
    "run-until-done / 陰陽互推 (operator 2026-11-27「我創造陰陽架構就是要讓他們互相推動不是浪費時間問問題等指示」): "
    "「需要你決定」只留給 operator 本人的權限（密碼、付錢、永久刪除、對外發送、金鑰、A770 負載）。這一行問的是分工或方向"
    "（{line!r}），那是對話之間自己的事：對話分三層（operator 2026-12-12，f1s_tiers.py）：主對話 Fable 統整、子對話 Opus、孫對話 Sonnet，子／孫完成即封存；令由收到的對話自己 claim 自己做，短平行用本對話的 Agent 子代理，需要自己脈絡的獨立任務才 start_session 開下一層子對話，不另開陰／陽常駐對話；陰的判決本來就是 f1s_yinyang.py tick 機械跑；方向取捨（停或改目標）量測後自己選一條，丟掉的選項寫一句理由。現在就做（claim／本對話的 Agent 子代理），"
    "做完只寫一行結果，不要再問。(push {n}/{cap})"
)


def routing_question(text: str) -> str | None:
    """The 「需要你決定」 line when it asks who works or which way to go and names no operator-only authority."""
    for hit in ROUTING_LINE.finditer(text[-TAIL_CHARS:]):
        line = hit.group(0)
        if ROUTING_WORDS.search(line) and not OPERATOR_ONLY.search(line):
            return line.strip()[:160]
    return None


# 「沒有下一步」 written beside 「這兩件事由 ai_darkhero curator 處理」 parks the chat on somebody else's move (operator
# 2026-11-28 correction 89de1c1f2079: ai_photo's chat closed on a closed order #73 and an unopened pair, then sat idle).
WAITING_SEAT = re.compile(
    r"(?:由|等|待|交給|留給)\s*(?:ai_darkhero|curator|L1|母對話|主對話|上層)[^\n。]{0,24}"
    r"(?:處理|決定|指派|派|開|重開|回覆|回應|發令|下令|核准)"
    r"|等(?:待|候)?(?:指派|派工|派任務|下一張令|新的?令|指示)", re.IGNORECASE)
REASON_WAITING = (
    "run-until-done / 陰陽互推 (operator 2026-11-28「為啥一堆對話…在等誰派任務卡在那邊…陰陽架構就是要讓他們互相推動」): "
    "這一行把回合停在等別的對話（{line!r}）。令已關閉、pair 沒開、沒人指派都不是閘：工作本身（移植、修、測、commit）不需要令，"
    "commit 就觸發 f1s_yinyang.py tick 機械判決；pair 自己開：python {yinyang} open <seat> --pair <name> --goal … "
    "--verify … --metric …。現在就做你能做的那一部分；只有 curator 能動的東西（_skill/technique_output、別的 cwd）已送 "
    "inbox 就算交出，其餘照做，不停下來等。(push {n}/{cap})"
)


def waiting_on_seat(text: str, cwd: str) -> str | None:
    """The closing line that parks this chat on the curator or on being dispatched; None in the curator's own seat,
    for quoted text, and for lines naming operator-only authority."""
    if Path(cwd or ".").name.lower() == "ai_darkhero":
        return None
    for line in text[-TAIL_CHARS:].splitlines():
        line = QUOTED.sub("", line)
        if WAITING_SEAT.search(line) and not OPERATOR_ONLY.search(line):
            return line.strip()[:160]
    return None


OPERATOR_DECISION = re.compile(r"需要你(?:決定|授權)|需要 ?operator ?(?:決定|授權)|\b(?:needs|requires) (?:your|the operator'?s?) "
                               r"(?:decision|authorit|approval)", re.IGNORECASE)


def _pinned_unshipped(transcript: Path) -> list[str]:
    """Pinned files this transcript edited that still differ from the shipped runtime; [] on any error."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import pinned_drift
        rows = pinned_drift.drifted()
        return pinned_drift.edited_by(transcript, [r["path"] for r in rows]) if rows else []
    except Exception:  # noqa: BLE001 - fail open: a broken checker never blocks a turn
        return []


def _origin_cwd(transcript: Path) -> str:
    """The cwd the session was opened in (its first transcript row that records one): the seat it serves. The Stop
    event's own cwd follows every `cd` of the turn, so a seat shell that ended in the hub root read as the curator."""
    try:
        with transcript.open("rb") as fh:
            for _ in range(200):
                raw = fh.readline()
                if not raw:
                    break
                try:
                    row = json.loads(raw.decode("utf-8-sig"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(row, dict) and str(row.get("cwd") or "").strip():
                    return str(row["cwd"])
    except OSError:
        pass
    return ""


def _open_orders(doc: dict, transcript: Path) -> tuple[str, list[dict]]:
    """(seat, the curator's open orders this conversation must answer) — curator_orders.py; ("", []) on any error
    (fail open). An order another conversation owns (it answered or claimed it) does not hold this turn: on 2026-10-28
    reopened jci_taipei#5 pushed every jci_taipei session, and only its owner had the evidence to answer."""
    try:
        cwd = _origin_cwd(transcript) or str(doc.get("cwd") or "")
        if not cwd.strip():
            return "", []
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import curator_orders
        seat = curator_orders.seat_of(cwd)
        return seat, curator_orders.open_orders(seat, session_id=str(doc.get("session_id") or ""))
    except Exception:  # noqa: BLE001 - fail open: a broken order store never blocks a turn
        return "", []


# ---------------------------------------------------------------- input / config


def _read_hook_input(stream) -> dict:
    raw = stream.buffer.read() if hasattr(stream, "buffer") else stream.read()
    if isinstance(raw, bytes):
        text = None
        for encoding in ("utf-8-sig", "utf-16", "cp950"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            return {}
    else:
        text = str(raw)
    try:
        doc = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        if CONFIG.is_file():
            loaded = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                for key in DEFAULTS:
                    if key in loaded:
                        cfg[key] = loaded[key]
    except (OSError, ValueError):
        pass  # a broken config file means defaults, never a crash
    return cfg


def _compile(patterns) -> list[re.Pattern]:
    out = []
    for item in patterns if isinstance(patterns, list) else []:
        try:
            out.append(re.compile(str(item), re.IGNORECASE))
        except re.error:
            continue
    return out


# ---------------------------------------------------------------- transcript


def _safe_transcript_path(doc: dict) -> Path | None:
    raw = str(doc.get("transcript_path") or "").strip()
    if not raw:
        return None
    try:
        path = Path(raw).expanduser().resolve()
        path.relative_to(CLAUDE_PROJECTS_ROOT.resolve())
        return path if path.is_file() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _tail_rows(path: Path):
    """Yield the transcript's last rows newest first, from a bounded tail read."""
    with path.open("rb") as fh:
        end = fh.seek(0, os.SEEK_END)
        start = max(0, end - TAIL_BYTES)
        fh.seek(start)
        data = fh.read(end - start)
    lines = data.split(b"\n")
    if start > 0 and lines:
        lines = lines[1:]  # the first fragment may be a cut record
    for raw in reversed(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(row, dict):
            yield row


def _blocks(row: dict) -> list:
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else []


def _is_human_prompt(row: dict) -> bool:
    if row.get("type") != "user":
        return False
    # A block's own reason comes back as an isMeta user row; counting it as a new prompt reset the per-prompt
    # cap on every push (93 of 93 logged blocks read 1/2, 2026-10-11..23). Same filter as claude-proof-hook.py.
    if any(row.get(flag) for flag in ("isMeta", "isCompactSummary", "isVisibleInTranscriptOnly")):
        return False
    blocks = _blocks(row)
    if not blocks:
        return False
    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
        return False
    # 2026-10-30: a background task's <task-notification> row has no isMeta flag but is tool output, not the
    # operator speaking — it must not open a new prompt budget (same rule as claude-proof-hook.py).
    text = "\n".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    return not text.lstrip().startswith("<task-notification>")


def closing_text(path: Path) -> tuple[str, str | None]:
    """Text the model produced after its last tool call, plus the prompt row's uuid.

    Walk backwards: assistant text blocks are collected until a tool_use block or a
    user row is met. The user row that ends the walk (or the nearest human prompt
    before it) identifies the turn for the per-turn budget.
    """
    parts: list[str] = []
    turn_uuid = None
    ended = False
    walked = 0
    for row in _tail_rows(path):
        walked += 1
        if walked > MAX_ROWS:
            break
        kind = row.get("type")
        if not ended:
            if kind == "assistant":
                blocks = _blocks(row)
                if any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks):
                    ended = True
                else:
                    for b in blocks:
                        if isinstance(b, dict) and b.get("type") == "text":
                            parts.insert(0, str(b.get("text") or ""))
                continue
            if kind == "user":
                ended = True
                if _is_human_prompt(row):
                    turn_uuid = str(row.get("uuid") or "")
                    break
                continue
            continue
        if _is_human_prompt(row):
            turn_uuid = str(row.get("uuid") or "")
            break
    return "\n".join(parts).strip(), turn_uuid


def closing_row_id(path: Path) -> str:
    """uuid of the newest assistant row: one Stop event, however many times the hook is invoked for it."""
    walked = 0
    for row in _tail_rows(path):
        walked += 1
        if walked > MAX_ROWS:
            break
        if row.get("type") == "assistant":
            return str(row.get("uuid") or "")
    return ""


def acted_since_feedback(path: Path) -> bool:
    """True when the model ran a tool after the last Stop-hook feedback row (or no such row is in the tail)."""
    walked = 0
    for row in _tail_rows(path):
        walked += 1
        if walked > MAX_ROWS:
            return True
        kind = row.get("type")
        if kind == "assistant" and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in _blocks(row)):
            return True
        if kind == "user":
            content = (row.get("message") or {}).get("content")
            text = content if isinstance(content, str) else " ".join(
                str(b.get("text") or "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
            if "Stop hook" in text[:900]:
                return False
    return True


# ---------------------------------------------------------------- state / log


def _state_path(session_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:80] or "unknown"
    return STATE_DIR / f"{safe}.json"


def _load_state(session_id: str) -> dict:
    try:
        doc = json.loads(_state_path(session_id).read_text(encoding="utf-8-sig"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(session_id: str, state: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        target = _state_path(session_id)
        staged = target.with_name(target.name + f".{os.getpid()}.tmp")
        staged.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(staged, target)
    except OSError:
        pass


def _log(entry: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with (STATE_DIR / "log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- decision


def judge(text: str, cfg: dict) -> tuple[str, str | None]:
    """Return ("block" | "allow", matched pattern or reason)."""
    tail = text[-TAIL_CHARS:]
    if not tail.strip():
        return "allow", "empty_closing"
    for pat in _compile(cfg.get("done_patterns")):
        if pat.search(tail):
            return "allow", f"done:{pat.pattern}"
    for pat in _compile(cfg.get("pending_patterns")):
        hit = pat.search(tail)
        if hit:
            return "block", hit.group(0)
    return "allow", "no_pending_marker"


def _issue_gaps(doc: dict) -> None:
    """The turn ends: the 「還沒解決的」 bullets of the final reply become routine orders for this conversation's seat
    (curator_orders.issue_gaps; operator 2026-11-17). Silent, fail open, no model call, not for subagent stops."""
    try:
        if doc.get("agent_id") or doc.get("isSidechain"):
            return
        path = _safe_transcript_path(doc)
        if path is None:
            return
        text, _ = closing_text(path)
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import curator_orders
        items = curator_orders.gap_items(text)
        if not items:
            return
        cwd = _origin_cwd(path) or str(doc.get("cwd") or "")
        if not cwd.strip():
            return
        seat = curator_orders.seat_of(cwd)
        if seat in ("", "unknown"):
            return
        curator_orders.issue_gaps(seat, items, text, session_id=str(doc.get("session_id") or ""))
    except Exception:  # noqa: BLE001 - fail open: gap orders never change the hook's decision
        pass


def evaluate(doc: dict, cfg: dict | None = None) -> dict | None:
    """Return the hook payload to print, or None for silence (= let the turn end)."""
    cfg = cfg or _config()
    payload = _decide(doc, cfg)
    if payload is None and cfg.get("enabled", True) and doc.get("hook_event_name") == "Stop":
        _issue_gaps(doc)
    return payload


def _decide(doc: dict, cfg: dict) -> dict | None:
    if not cfg.get("enabled", True):
        return None
    if doc.get("hook_event_name") != "Stop":
        return None
    session_id = str(doc.get("session_id") or "")
    path = _safe_transcript_path(doc)
    if path is None:
        return None
    text, turn_uuid = closing_text(path)
    verdict, matched = judge(text, cfg)
    routing = routing_question(text)
    decided = bool(OPERATOR_DECISION.search(text[-TAIL_CHARS:])) and not routing
    pinned = [] if decided else _pinned_unshipped(path)
    seat, orders = ("", []) if decided or pinned else _open_orders(doc, path)
    # An unwatched capture is checked even after 「需要你決定」: a decision line does not watch a recording.
    capture = None if pinned or orders else _unattended_capture(text, session_id)
    waiting = None if decided or pinned or routing else waiting_on_seat(text, _origin_cwd(path) or str(doc.get("cwd") or ""))
    if pinned:
        verdict, matched = "block", "pinned_unshipped:" + ",".join(pinned)
    elif routing:
        verdict, matched = "block", "routing_question:" + routing
    elif waiting:
        verdict, matched = "block", "waiting_on_seat:" + waiting
    elif orders:
        verdict, matched = "block", f"curator_orders:{seat}#" + ",".join(str(o.get("n")) for o in orders)
    elif capture:
        verdict, matched = "block", f"unattended_capture:{capture}"
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "session_id": session_id,
        "cwd": str(doc.get("cwd") or ""),
        "stop_hook_active": bool(doc.get("stop_hook_active")),
        "turn": turn_uuid,
        "verdict": verdict,
        "matched": matched,
        "closing_chars": len(text),
    }
    if verdict != "block":
        _log(entry)
        return None

    state = _load_state(session_id)
    ignored = list(state.get("ignored") or [])
    standing = str(matched).startswith(STANDING_REASONS)
    if (doc.get("stop_hook_active") and str(state.get("last_matched") or "").startswith(STANDING_REASONS)
            and not acted_since_feedback(path)):
        # The model read this block and answered with text alone: the same block again only re-reads the context
        # (2026-11-22: 24 of 29 pinned-file blocks in the curator chat in two days drew no tool call). Not repeated in
        # this session; a different reason (another file, another order) still blocks.
        if state["last_matched"] not in ignored:
            ignored.append(state["last_matched"])
    if standing and matched in ignored:
        entry.update({"verdict": "allow", "matched": f"ignored_repeat:{matched}"})
        state["ignored"] = ignored[-20:]
        _save_state(session_id, state)
        _log(entry)
        return None
    if state.get("turn") != turn_uuid:
        state = {"turn": turn_uuid, "blocks": 0, "session_blocks": int(state.get("session_blocks") or 0)}
    state["ignored"] = ignored[-20:]
    state["last_matched"] = matched
    per_turn = int(cfg.get("max_blocks_per_turn") or 0)
    per_session = int(cfg.get("max_blocks_per_session") or 0)
    # The hook is invoked twice per Stop where settings register it twice; both counted, so one Stop spent the whole
    # per-prompt budget and the next reason (routing, waiting) was never delivered (108 same-second double blocks
    # 2026-11-22..29; ai_photo 11-27 21:33:59 read 1/2 and 2/2 in one second). The same reply is one push.
    row_id = closing_row_id(path)
    same_stop = bool(row_id) and state.get("last_row") == row_id and int(state.get("blocks", 0)) > 0
    state["last_row"] = row_id
    if same_stop:
        _save_state(session_id, state)
        entry.update({"matched": f"same_stop:{matched}", "blocks": state.get("blocks"),
                      "session_blocks": state.get("session_blocks")})
        _log(entry)
    elif state.get("blocks", 0) >= per_turn or state.get("session_blocks", 0) >= per_session:
        entry.update({"verdict": "allow", "matched": f"budget_exhausted:{matched}",
                      "blocks": state.get("blocks"), "session_blocks": state.get("session_blocks")})
        _log(entry)
        return None
    else:
        state["blocks"] = int(state.get("blocks", 0)) + 1
        state["session_blocks"] = int(state.get("session_blocks", 0)) + 1
        state["last"] = entry["ts"]
        _save_state(session_id, state)
        entry.update({"blocks": state["blocks"], "session_blocks": state["session_blocks"]})
        _log(entry)
    if pinned:
        import pinned_drift
        reason = REASON_PINNED.format(paths=", ".join(pinned), command=pinned_drift.ship_command(pinned),
                                      n=state["blocks"], cap=per_turn)
    elif routing:
        reason = REASON_ROUTING.format(line=routing, n=state["blocks"], cap=per_turn)
    elif waiting:
        reason = REASON_WAITING.format(line=waiting, yinyang=Path(__file__).resolve().parent / "f1s_yinyang.py",
                                       n=state["blocks"], cap=per_turn)
    elif orders:
        import curator_orders
        reason = REASON_ORDERS.format(orders=", ".join(f"#{o.get('n')} {o.get('title')}" for o in orders), seat=seat,
                                      command=f"python {curator_orders.__file__} answer {seat}",
                                      n=state["blocks"], cap=per_turn)
    elif capture:
        reason = REASON_CAPTURE.format(matched=capture, n=state["blocks"], cap=per_turn)
    else:
        reason = REASON.format(matched=f" (matched: {matched!r})", n=state["blocks"], cap=per_turn)
    return {"decision": "block", "reason": reason}


def main() -> int:
    doc = _read_hook_input(sys.stdin)
    payload = evaluate(doc)
    if payload:
        print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
