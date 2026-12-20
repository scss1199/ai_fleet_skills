#!/usr/bin/env python3
"""f1s_audit.py -- every step of every Claude conversation is reviewed by rules, at no model cost, and F1S hears what they found.

operator 2026-11-04: 「讓f1s嚴格把手未來任何對話不論在哪個cwd或是否新開或正在跑每一步都要審查模型/用量/免費模型/工作流/技能樹/喚醒機制/收尾機制/分流機制/等等...
任何模型運作都要審查並回饋給f1s」.

claude_session_hook.py calls step() on every PostToolUse, so a chat already running is covered from its next tool call: the hook loads this
file fresh each time. It reads the hook input and the transcript tail, writes only when a rule fires, and never blocks (T1 f1s). A chat is told
a finding at its 1st, 5th and 20th occurrence, one line at a time; every occurrence is counted either way.

  model     subagent asked for Opus or Fable; a seat without the Sonnet subagent default
  usage     context over the 300K window; a 50K+ cache rewrite; a tool result over 20K chars
  free      web search or fetch the free pool answers; Explore where f1s_map answers; 8 reads in a row
  route     page text or an image read into context; with free.web_direct and usage.big_result each hint names the exact
            command for that call, once per chat, and status shows per seat how many hints were followed
  workflow  same command three times; foreground sleep; test and commit chained; git push outside git_smart
  skill     a site a skill already reads, opened in the browser
  wake      a background run for a seconds-long command; a chat woken 4+ times in a row by machines
  closing   wrap_up with buttons; a chat left idle with no closing line (sweep, which f1s_control.tick repeats every 3 days)
  code      an edit that leaves a .py or .json file unloadable (compiler, ruff undefined names, JSON parser): said at every one
  security  a decoy string (HONEYTOKEN_DECOYS, fake by construction) in a tool call's input or output: something read a place it should not
  dispatch  editing another seat's files instead of ordering that seat; a session for another seat left nested under this chat

    python f1s_audit.py status [--seat S] [--days 7]   counts per seat and rule, from the store
    python f1s_audit.py sweep [--days 3]               replay transcripts, store what the rules would have said as the baseline
Store: _registry/f1s-audit.json (one file, overwritten). "enabled": false switches step() off.
"""
from __future__ import annotations

import collections
import glob
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
HUB = Path(HERE).parents[1]
STATE = HUB / "_registry" / "f1s-audit.json"
PROJECTS = Path.home() / ".claude" / "projects"

TAIL_BYTES = 256_000
CONTEXT_CAP = 300_000
COLD_WRITE = 50_000
BIG_RESULT = 20_000
WAKE_RUN = 4
SAY_AT = (1, 5, 20)
SESSION_SAYS = 15
KEEP_DAYS = 14
KEEP_SESSIONS = 40
RECUR_MIN = 10          # a rule this many times in FEED_DAYS is worth the curator's line
FEED_DAYS = 7
FEED_SEATS = 4
FEED_CHARS = 500
IDLE_S = 12 * 3600

SHELL = ("Bash", "PowerShell", "Shell", "shell", "shell_command", "exec_command")        # Claude, Cursor, Codex
AGENT = ("Agent", "Task")
EDIT = ("Edit", "Write", "NotebookEdit")
BROWSER_OPEN = ("mcp__Claude_Browser__navigate", "mcp__Claude_Browser__preview_start", "mcp__claude-in-chrome__navigate")
START_SESSION = "mcp__ccd_session__start_session"
DETACH = "mcp__ccd_session_mgmt__detach_session"
SITE_SKILL = ((re.compile(r"instagram\.com|threads\.(com|net)"), "social-read"), (re.compile(r"linkedin\.com/jobs"), "linkedin-jobs"))
SEAT_PATH = re.compile(r"ai_workspace[\\/]+(ai_[A-Za-z0-9_]+|jci_taipei|sdnext[A-Za-z0-9_]*)[\\/]", re.I)
SLEEP = re.compile(r"(^|[;&|\s])(sleep\s+([3-9]\d|\d{3,})\b|Start-Sleep\s+(-Seconds\s+)?([3-9]\d|\d{3,})\b)")
TEST_COMMIT = re.compile(r"pytest\b.*(&&|;|\|\|).*(git\s+(-C\s+\S+\s+)?commit|git_smart\.(?:py|exe)\s+commit)", re.S)
RAW_PUSH = re.compile(r"(^|[;&|\s])git\s+(-C\s+\S+\s+)?push\b")
TEST_FILE = re.compile(r"(^|[\\/])(test_[^\\/]*\.py|[^\\/]*_test\.(py|go)|[^\\/]*\.(test|spec)\.[cm]?[jt]sx?)$", re.I)
TEST_OFF = re.compile(r"pytest\.(mark\.)?(skip|xfail)|unittest\.skip|\b(it|test|describe)\.(skip|todo)\b|\bx(it|describe)\(|\bt\.Skip\(")
TEST_REMOVE = re.compile(r"(^|[;&|(\s])(rm|del|erase|git\s+(-C\s+\S+\s+)?rm|Remove-Item|unlink)\b[^;&|\n]*(test_[^\s\"';&|]*\.py|[^\s\"';&|]*_test\.(py|go)|[^\s\"';&|]*\.(test|spec)\.[cm]?[jt]sx?)", re.I)
REREAD_AT = 3           # the Nth whole-file Read of one path with no edit to it in between
TEST_CHECK = re.compile(r"\bassert\b|\bexpect\(|\.assert[A-Z_a-z]*\(|pytest\.raises")
# retire in place: a superseded file parked beside the data under a name nobody reads again (operator 2026-11-29 「為什麼有
# 那麼多留不會再去運作的垃圾檔案習慣…找到哪一段思考機制」: "never delete" was being answered with a sibling _old / .bak)
RETIRE_DIR = r"(?:_old|_bak|_backup|_backups|_archive|_archived|_deprecated|_unused|old_versions?)"
RETIRE_PATH = re.compile(r"(?:^|[\\/\s\"'=(])" + RETIRE_DIR + r"(?:[\\/\s\"')]|$)|\.(?:bak|orig|old|MIGRATED-bak)(?:[-.][-.\w]*)?(?:[\s\"')]|$)", re.I)
MOVE_VERB = re.compile(r"(^|[;&|(\s])(mv|move|cp|copy|ren|rename|mkdir|md|robocopy|xcopy|Move-Item|Copy-Item|Rename-Item|New-Item)\b|shutil\.(move|copy\w*)|os\.(rename|replace|makedirs|mkdir)|\.(rename|mkdir)\(", re.I)
SCRATCH_DIR = re.compile(r"(?:^|[\\/\s\"'=(])(_frames|_tmp|_temp|_scratch|_work|_crops)(?:[\\/\s\"')]|$)", re.I)
MAKE_DIR = re.compile(r"(^|[;&|(\s])(mkdir|md|New-Item)\b|makedirs|\.mkdir\(|ffmpeg\b", re.I)
TEMP_ROOT = re.compile(r"[\\/]te?mp[\\/]|scratchpad|%TEMP%|\$env:TEMP|\$TEMP|\$TMP|gettempdir|mkdtemp|tempfile", re.I)
TRASH = re.compile(r"[\\/]_delete[\\/]", re.I)
CODE_FILE = re.compile(r"\.(py|ps1|js|ts|mjs|sh|go|rs)$", re.I)
RETIRE_LITERAL = re.compile(r"[\"'][^\"'\n]{0,40}(?:(?:^|(?<=[\"'\\/]))" + RETIRE_DIR + r"(?=[\"'\\/])|\.(?:bak|MIGRATED-bak))[^\"'\n]{0,10}[\"']", re.I)
QUICK = re.compile(r"^\s*(cd\s+\S+\s*(&&|;)\s*)*(git\s|ls\b|cat\b|wc\b|grep\b|rg\b|python\s+-m\s+py_compile\b)")

TEXT = {
    "habit.worktree": "git worktree: the fleet does not use worktrees (T1 no-worktree, operator 2026-12-13); work in this checkout: no isolation worktree on Agent, use_worktree false on a session start, no git worktree add; parallel units split by file (f1s_parallel.py plan)",
    "model.subagent_opus": "subagent on Opus or Fable: judgment only; carrying out a clear brief runs on Sonnet",
    "model.seat_budget_missing": "this seat has no Sonnet subagent default: python %AI_WORKSPACE%\\_skill\\engines\\apply_seat_budget.py",
    "usage.context_over_limit": "context above 300K: every call re-reads it; park at the next milestone and open a new chat (goal_compact.py park)",
    "usage.fat_run": "5 execution calls in a row in a chat over the FAT CHAT line, each re-reading all of it: hand the rest of this work to the Agent tool with a brief (files, what done looks like) - independent pieces as several Agent calls in one message, so they run in parallel and only their reports come back here. Keep decisions and the reply here",
    "usage.big_result": "tool result over 20K chars: narrow it (offset/limit, head_limit) or ask f1s_map.py for the fact",
    "free.web_direct": "web read on Claude tokens: skill mtm-api-pool-offload does search, fetch and summary on the free pool",
    "free.explore_subagent": "Explore subagent: f1s_map.py answers file questions with checked quotes at 0 Claude tokens; try it first",
    "verify.test_removed": "a test file deleted by shell: a failing test removed instead of fixed proves nothing (reward hacking). Fix the code under test; if the test is obsolete, say which behaviour left and why in the report. Hint only, nothing is blocked",
    "free.reread_same_file": "the same whole file read a 3rd time with no edit in between: the first read is still in context. Use offset/limit for the part you need, or grep, instead of re-reading it all",
    "workflow.retry_same": "same command three times: read the failure and change something, or stop",
    "workflow.retry_same_error": "two different commands died with the same error: the error names the cause; fix that before the next command, or stop",
    "workflow.sleep_poll": "foreground sleep holds the turn: use a background waiter that exits on the condition",
    "workflow.test_commit_chain": "test and commit in one command: run the test, read it, then commit",
    "workflow.raw_git_push": "git push outside git_smart: %AI_WORKSPACE%\\_skill\\engines\\git_smart.exe commit-push <repo> --files PATH..., or git_smart.exe push <repo> once committed",
    "wake.short_background": "background run for a seconds-long command: its notification re-reads the whole chat; run it in the foreground",
    "wake.machine_run": "4+ machine wakes in a row: wait on all of them with one waiter, and leave rider results for when you need them",
    "verify.test_weakened": "this edit drops checks from a test file or switches a test off: a test changed until it passes proves nothing (reward hacking). Fix the code under test; if the check itself was wrong, name the dropped check and the reason in the report",
    "residue.retire_in_place": "a superseded file parked beside the data (_old/_bak/_archive folder, .bak/.orig copy): nobody reads it again and it never drains. A git-tracked file: edit it, git is the backup. A redone result: overwrite the same name. Anything else that must leave: move it to C:/ai_workspace/_delete/<date>-<cwd>/",
    "residue.retire_branch": "this code parks stale output in a sibling _old/.bak forever: the engine that wrote a regenerable file overwrites or removes it itself; write no retire branch",
    "residue.scratch_in_tree": "intermediate files (frames, crops, trial output) made inside the data tree stay there: write them under %TEMP% or the session scratchpad and keep only the finished result",
    "closing.wrapup_buttons": "wrap_up with buttons: decide it yourself; an operator-only step is one plain line",
    "dispatch.other_seat_edit": "editing another seat's files: send that seat an order (curator_orders.py issue; its main chat loads the file, no send_message), or a SUBMIT if you are not the curator",
    "dispatch.nested_seat_session": "a session for another seat now nests under this chat: detach_session it now; next time deliver the order to that seat's main chat (curator_orders.py issue, no send_message) and let it start its own children",
    "dispatch.routine_to_fat_chat": "a routine result sent by send_message into a chat that re-reads 150K+ per call: it wakes that chat for a note nobody must decide on. File it instead: python %AI_WORKSPACE%/_skill/engines/inbox.py send <seat> <you> --kind note '<result + evidence path>' (read at its next turn, 0 wakes); send_message stays for orders, questions, blockers and anything that needs a decision",
    "security.honeytoken": "a decoy string (HONEYTOKEN-F1S-...) appeared in this step: something read or copied a place it must not; stop, find which call touched it, and do not repeat it. Hint only, nothing is blocked",
    "triage.model_architecture_ro": "design model architecture: conduct backtesting validation to ensure adjustments have clear advantages",
    "triage.data_sync_consistency": "data synchronization: immediately audit execution status of other team members to ensure task consistency",
}
# operator 2026-12-08: 3 days outside ai_darkhero, tool calls made above the FAT CHAT line: Bash 1054, browser 621, Agent 17.
# Every FAT_RUN-th execution call in a row there (no Agent call between) is named; edits and bookkeeping calls do not count.
FAT_RUN = 5
FAT_FLOOR = 100_000         # under this no FAT CHAT line can apply, so the setting is not even read
FAT_EXEC = SHELL + ("Read", "Grep", "Glob")
FAT_BROWSER = re.compile(r"^mcp__(Claude_Browser|claude-in-chrome|computer-use)__")
HONEYTOKEN_DECOYS = ("HONEYTOKEN-F1S-7c1e90aa-DECOY", "HONEYTOKEN-F1S-sk-decoy-3d52b8f4")   # fake; no file holds them, so any sighting is a stray read
LINT = ("F821", "F823")     # undefined name, local read before assignment: code that runs until that line and then dies
LINT_BYTES = 400_000
# operator 2026-12-13 「那統一不要用工作樹紀錄成f1s習慣並推廣」: named at the step that would create one, in every cwd.
WORKTREE_CMD = re.compile(r"\bgit\b[^|;&\n]*\bworktree\s+add\b")
SESSION_START = re.compile(r"(start_session|hand_off_to_session)$")


def makes_worktree(tool: str, inp: dict, cmd: str) -> bool:
    if tool in AGENT:
        return str(inp.get("isolation") or "").lower() == "worktree"
    if tool == "EnterWorktree":
        return True
    if SESSION_START.search(tool):
        return inp.get("use_worktree") is True
    return bool(cmd and WORKTREE_CMD.search(cmd))


SILENT = {"code.broken", "usage.cold_write", "closing.left_open", "free.read_streak"}      # counted, never said: nothing to do about it at this step

# route: paid work a free route covers, told with the command for THIS call (operator 2026-11-16 「把免費池和技能推廣到其他cwd」).
# Every cwd's PostToolUse runs this file, so a hint reaches each one at the step that needs it: no order, no wake, no model call.
# 7-day baseline before it (2026-11-16): 2,170 WebSearch/Fetch, page-text and image Read calls outside ai_darkhero against 54 free-route calls.
PAGE_READ = re.compile(r"^mcp__(Claude_Browser|claude-in-chrome)__(get_page_text|read_page)$")
IMAGE = re.compile(r"\.(png|jpe?g|webp|gif|bmp)$", re.I)
SOCIAL = re.compile(r"instagram\.com|threads\.(com|net)")
URL = re.compile(r"https?://[^\s\"'<>)]+")
ENG = "python %AI_WORKSPACE%\\_skill\\engines\\"
SOCIAL_READ = "%AI_WORKSPACE%\\ai_darkhero\\rust\\target\\deploy\\hk_hubcur.exe social-read"
ONCE = {"free.web_direct", "route.page_read", "route.image_text"}     # a route hint is said once per chat, at the first call
FOLLOW = {      # the route each hint names: a later shell command or Skill load matching it in the same chat counts as followed
    "free.web_direct": re.compile(r"distill-url|social-read|mtm-api-pool-offload"),
    "route.page_read": re.compile(r"distill-url|social-read|atlas\.py|web-page-atlas|mtm-api-pool-offload"),
    "route.image_text": re.compile(r"image_ocr|mtm-api-pool-offload"),
    "usage.big_result": re.compile(r"f1s_map|f1s_station"),
    "free.read_streak": re.compile(r"f1s_map"),
}


def size(u: dict) -> int:
    return (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)


def tail_rows(path: str, limit: int = TAIL_BYTES) -> list[dict]:
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        fh.seek(max(0, end - limit))
        data = fh.read()
    lines = data.split(b"\n")
    if end > limit:
        lines = lines[1:]
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def _blocks(row: dict) -> list:
    content = (row.get("message") or {}).get("content")
    return content if isinstance(content, list) else []


def _user_text(row: dict) -> str:
    """The text of a turn opener, "" for a tool result row."""
    if row.get("type") != "user" or row.get("isSidechain"):
        return ""
    content = (row.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    return " ".join(b.get("text") or "" for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def is_machine(text: str) -> bool:
    head = text.lstrip()[:900]
    return "<task-notification>" in head or "F1S LIVE" in head or "Stop hook" in head or "<side-sessions-event>" in head


def _calls_before(rows: list[dict], tool_id: str | None) -> list[dict]:
    calls = []
    for row in rows:
        if row.get("type") != "assistant":
            continue
        for b in _blocks(row):
            if isinstance(b, dict) and b.get("type") == "tool_use":
                if tool_id and b.get("id") == tool_id:
                    return calls
                calls.append(b)
    return calls


def _error_sig(text: str) -> str:
    """f1s_daily's error signature (first meaningful line, paths / numbers / quoted values folded); a bare first line if it is missing."""
    try:
        spec = importlib.util.spec_from_file_location("f1s_daily_sig", os.path.join(HERE, "f1s_daily.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.error_sig(text)
    except Exception:  # noqa: BLE001 - the digest's folding is a refinement, not a dependency
        return next((ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("Exit code")), "")[:140]


def _shell_outcomes(rows: list[dict], tool_id: str | None) -> list[tuple[str, str | None]]:
    """(command, error signature or None for a success) for every shell call before `tool_id` that has a result."""
    results = {}
    for row in rows:
        if row.get("type") != "user":
            continue
        for b in _blocks(row):
            if isinstance(b, dict) and b.get("type") == "tool_result":
                body = b.get("content")
                if isinstance(body, list):
                    body = " ".join(str(x.get("text") or "") for x in body if isinstance(x, dict))
                results[b.get("tool_use_id")] = (_error_sig(str(body or "")) or "error") if b.get("is_error") else None
    return [(str((c.get("input") or {}).get("command") or ""), results[c["id"]])
            for c in _calls_before(rows, tool_id) if c.get("name") in SHELL and c.get("id") in results]


def _last_usage(rows: list[dict]) -> dict:
    for row in reversed(rows):
        if row.get("type") == "assistant" and (row.get("message") or {}).get("usage"):
            return row["message"]["usage"]
    return {}


def _wake_run(rows: list[dict], tool_id: str | None) -> int:
    """Machine wakes in a row, counted once, on the first tool call after the last one."""
    run, first = 0, None
    for i in range(len(rows) - 1, -1, -1):
        text = _user_text(rows[i])
        if not text.strip():
            continue
        if not is_machine(text):
            break
        if first is None:
            first = i
        run += 1
    if first is None or run < WAKE_RUN:
        return 0
    return 0 if _calls_before(rows[first:], tool_id) else run


def _detached_after(rows: list[dict], tool_id: str | None) -> bool:
    """A detach_session sent in the same message as the start, after it."""
    seen = tool_id is None
    for row in rows:
        for b in _blocks(row) if row.get("type") == "assistant" else ():
            if isinstance(b, dict) and b.get("type") == "tool_use":
                if b.get("id") == tool_id:
                    seen = True
                elif seen and b.get("name") == DETACH:
                    return True
    return False


SEND = ("SendMessage", "mcp__ccd_session_mgmt__send_message")
# A message that needs the receiver's judgment or action; everything else is a report the receiver only reads.
JUDGMENT = re.compile(r"(?i)\b(please|cannot|can't|refused|blocked|blocker|decide|question|urgent|task|verbatim|operator|must|should|need(s|ed)?|"
                      r"continue|resume|finish|land|stop|taskstop|reopen|fail(ed|ure)?|error|regression|wrong|stall(s|ed)?|retired|add|waiting|spec|run)\b"
                      r"|需要你|請|不能|失敗|阻擋|決定|令\s*#|order\s*#|\?\s*$")
# positive evidence of a report: a result, a commit, a pass; a note with none of these is not called routine either
REPORT = re.compile(r"(?i)\b(shipped|applied|closed|committed|commit [0-9a-f]{7,}|proved|passed|pass|result|report|done|0 changes?)\b|已出貨|已完成|已推送|沒有新 commit")


def routine_message(text: str) -> bool:
    """A result/status note: it reports something finished and asks, orders and blocks nothing. Conservative on purpose: a message
    that needs the receiver's judgment must still wake it, so anything unclear counts as judgment."""
    return bool(text and text.strip()) and bool(REPORT.search(text)) and not JUDGMENT.search(text)



def target_tokens(session_id: str, projects: Path = PROJECTS) -> int:
    """Context the target chat re-reads per call, 0 = unknown (never fires on unknown)."""
    try:
        import f1s_live
        for path in projects.glob(f"*/{session_id}.jsonl"):
            return f1s_live.context_tokens(path, settled=True)
    except Exception:
        pass
    return 0


def fat_line() -> int:
    try:
        import curator_orders
        return curator_orders._handoff_over()
    except Exception:
        return 150_000


def test_weakened(path: str, old: str, new: str) -> bool:
    """An edit that leaves a test file checking less: fewer assertions than the text it replaces, or a skip/xfail that was not there.
    The check is the reward, and an agent paid by the reward edits the check before the code (article 0a087c, 2026-11-22):
    judged on the edit itself, never on what the model says it intends."""
    if not TEST_FILE.search(path):
        return False
    if len(TEST_OFF.findall(new)) > len(TEST_OFF.findall(old)):
        return True
    return len(TEST_CHECK.findall(new)) < len(TEST_CHECK.findall(old))


def check(tool: str, inp: dict, response_chars: int, rows: list[dict], seat: str, tool_id: str | None = None, hub: Path = HUB, response_text: str = "") -> list[str]:
    """Rule names this step breaks, most useful first. Pure apart from one os.path check on Agent calls, so a sweep replays what a live chat saw."""
    found = []
    inp = inp if isinstance(inp, dict) else {}
    cmd = str(inp.get("command") or "") if tool in SHELL else ""
    if any(d in response_text or d in json.dumps(inp, ensure_ascii=False, default=str) for d in HONEYTOKEN_DECOYS):
        found.append("security.honeytoken")
    if makes_worktree(tool, inp, cmd):
        found.append("habit.worktree")
    if tool in AGENT:
        if str(inp.get("model") or "").lower() in ("opus", "fable"):
            found.append("model.subagent_opus")
        if inp.get("subagent_type") == "Explore":
            found.append("free.explore_subagent")
        if inp.get("subagent_type") == "web-fetch":
            found.append("free.web_direct")
        if seat and not (hub / seat / ".claude" / "agents" / "general-purpose.md").is_file():
            found.append("model.seat_budget_missing")
    if tool in ("WebSearch", "WebFetch"):
        found.append("free.web_direct")
    if tool in BROWSER_OPEN:
        url = str(inp.get("url") or "")
        found += [f"skill.{skill}" for pattern, skill in SITE_SKILL if pattern.search(url)]
    if PAGE_READ.match(tool):
        found.append("route.page_read")
    if tool == "Read" and IMAGE.search(str(inp.get("file_path") or "")):
        found.append("route.image_text")
    if tool in EDIT:
        match = SEAT_PATH.search(str(inp.get("file_path") or inp.get("notebook_path") or ""))
        if match and seat and match.group(1).lower() != seat.lower():
            found.append("dispatch.other_seat_edit")
        path = str(inp.get("file_path") or "")
        added = str(inp.get("content") or inp.get("new_string") or "")
        if RETIRE_PATH.search(path + " ") and not TRASH.search(path):
            found.append("residue.retire_in_place")
        elif CODE_FILE.search(path) and not TEST_FILE.search(path) and RETIRE_LITERAL.search(added) and not RETIRE_LITERAL.search(str(inp.get("old_string") or "")):
            found.append("residue.retire_branch")
        if tool == "Edit" and test_weakened(str(inp.get("file_path") or ""), str(inp.get("old_string") or ""), str(inp.get("new_string") or "")):
            found.append("verify.test_weakened")
    if tool == "Read" and not inp.get("offset") and not inp.get("limit") and inp.get("file_path"):
        path = str(inp["file_path"])
        n = 1
        for c in reversed(_calls_before(rows, tool_id)):
            ci = c.get("input") or {}
            if c.get("name") in EDIT and str(ci.get("file_path") or "") == path:
                break
            if c.get("name") == "Read" and str(ci.get("file_path") or "") == path and not ci.get("offset") and not ci.get("limit"):
                n += 1
        if n == REREAD_AT:
            found.append("free.reread_same_file")
    if cmd:
        if TEST_REMOVE.search(cmd) and not TRASH.search(cmd):
            found.append("verify.test_removed")
        if not TRASH.search(cmd) and MOVE_VERB.search(cmd) and RETIRE_PATH.search(cmd):
            found.append("residue.retire_in_place")
        if MAKE_DIR.search(cmd) and SCRATCH_DIR.search(cmd) and not TEMP_ROOT.search(cmd) and not TRASH.search(cmd):
            found.append("residue.scratch_in_tree")
        if RAW_PUSH.search(cmd):
            found.append("workflow.raw_git_push")
        if TEST_COMMIT.search(cmd):
            found.append("workflow.test_commit_chain")
        if SLEEP.search(cmd) and not inp.get("run_in_background"):
            found.append("workflow.sleep_poll")
        if inp.get("run_in_background") and QUICK.match(cmd) and "while" not in cmd:
            found.append("wake.short_background")
        prior = [str((c.get("input") or {}).get("command") or "") for c in _calls_before(rows, tool_id) if c.get("name") in SHELL][-2:]
        if prior == [cmd, cmd]:
            found.append("workflow.retry_same")
        done = _shell_outcomes(rows, tool_id)[-2:]     # the command already changed once and the error did not (TokenEconomizer, 2026-11-13)
        if len(done) == 2 and done[0][1] and done[0][1] == done[1][1] and done[0][0] != done[1][0]:
            found.append("workflow.retry_same_error")
    if tool in SEND and str(inp.get("to") or "").startswith("local_") and routine_message(str(inp.get("message") or "")):
        if target_tokens(str(inp["to"])) > fat_line():
            found.append("dispatch.routine_to_fat_chat")
    if tool == START_SESSION:
        match = SEAT_PATH.search(str(inp.get("cwd") or "") + "\\")
        if match and seat and match.group(1).lower() != seat.lower() and not _detached_after(rows, tool_id):
            found.append("dispatch.nested_seat_session")
    if tool == "mcp__ccd_turn__wrap_up" and (inp.get("ask") or inp.get("actions")):
        found.append("closing.wrapup_buttons")
    if _wake_run(rows, tool_id):
        found.append("wake.machine_run")
    usage = _last_usage(rows)
    if (tool in FAT_EXEC or FAT_BROWSER.match(tool)) and size(usage) > FAT_FLOOR and size(usage) > fat_line():
        run = 1
        for c in reversed(_calls_before(rows, tool_id)):
            name = str(c.get("name") or "")
            if name in AGENT:
                break
            run += name in FAT_EXEC or bool(FAT_BROWSER.match(name))
        if run % FAT_RUN == 0:
            found.append("usage.fat_run")
    if size(usage) > CONTEXT_CAP:
        found.append("usage.context_over_limit")
    if (usage.get("cache_creation_input_tokens") or 0) >= COLD_WRITE:
        found.append("usage.cold_write")
    if response_chars >= BIG_RESULT:
        found.append("usage.big_result")
    return found


def code_fault(path: str, lint=None) -> str:
    """'' when the file an edit just wrote still loads, else 'line N: what' (article e44f0dedb8: an outside tool checks
    the agent's output while it works, so the agent hears the fault at this step and not from a failing run later).

    .py: the compiler, then ruff on undefined names only (style is not a fault). .json: the parser. Any other file,
    a big one, a missing ruff or a slow one: '' - this is a check, never a gate."""
    low = path.lower()
    if not low.endswith((".py", ".json")):
        return ""
    try:
        if os.path.getsize(path) > LINT_BYTES:
            return ""
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return ""
    if low.endswith(".json"):
        try:
            json.loads(raw.decode("utf-8-sig"))
        except UnicodeDecodeError:
            return ""
        except ValueError as exc:
            return f"line {getattr(exc, 'lineno', '?')}: not valid JSON ({getattr(exc, 'msg', exc)})"
        return ""
    try:
        compile(raw, path, "exec", dont_inherit=True)
    except SyntaxError as exc:
        return f"line {exc.lineno}: {exc.msg}"
    except ValueError:
        return ""
    return (lint or _ruff)(path)


def _ruff(path: str) -> str:
    import shutil
    import subprocess
    exe = shutil.which("ruff")
    if not exe:
        return ""
    try:
        out = subprocess.run([exe, "check", "--isolated", "--no-cache", "--quiet", "--output-format", "concise",
                              "--select", ",".join(LINT), path], capture_output=True, text=True, timeout=5,
                             encoding="utf-8", errors="replace", creationflags=0x08000000 if os.name == "nt" else 0).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    hits = [m.groups() for m in re.finditer(r":(\d+):\d+: (F\d+ [^\n]+)", out)]
    if not hits:
        return ""
    return f"line {hits[0][0]}: {hits[0][1].strip()}" + (f" (+{len(hits) - 1} more)" if len(hits) > 1 else "")


def _load() -> dict:
    """A missing file is an empty store. A file another chat holds raises: an empty doc saved over it would wipe every seat's counts."""
    try:
        text = STATE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"enabled": True, "seats": {}}
    if not text.strip(" \t\r\n\x00"):  # zero-filled by a power loss (2026-12-11): nothing left to keep, start again
        return {"enabled": True, "seats": {}}
    return json.loads(text)


def _save(doc: dict) -> None:
    tmp = STATE.with_name(f"{STATE.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        for attempt in range(5):  # Windows: a reader holding STATE makes os.replace raise PermissionError
            try:
                os.replace(tmp, STATE)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        try:
            tmp.unlink()  # still there only when the write or replace failed
        except OSError:
            pass


def _prune(entry: dict) -> None:
    for day in sorted(entry["days"])[:-KEEP_DAYS]:
        del entry["days"][day]
    for sid in list(entry["sessions"])[:-KEEP_SESSIONS]:
        del entry["sessions"][sid]


def note(seat: str, session: str, rules: list[str], now: float | None = None, texts: dict | None = None, uses: tuple = ()) -> str:
    """Count every rule and return the line this chat should read now, "" when none is due.

    A route hint said here is counted as hint.<rule>; `uses` (routes this step ran, see route_uses) count once per chat as
    followed.<rule> when that chat was given the hint, so status shows hints given / followed per seat."""
    doc = _load()
    if doc.get("enabled") is False:
        return ""
    entry = doc.setdefault("seats", {}).setdefault(seat, {"days": {}, "sessions": {}})
    day = entry["days"].setdefault(time.strftime("%Y-%m-%d", time.localtime(now or time.time())), {})
    chat = entry["sessions"].setdefault(session, {})
    line, changed = "", bool(rules)
    for rule in rules:
        day[rule] = day.get(rule, 0) + 1
        chat[rule] = chat.get(rule, 0) + 1
        due = chat[rule] in ((1,) if rule in ONCE else SAY_AT)
        said = not line and rule not in SILENT and due and chat.get("_said", 0) < SESSION_SAYS
        if said:
            chat["_said"] = chat.get("_said", 0) + 1
            line = f"F1S AUDIT {rule} (x{chat[rule]} this chat): {(texts or {}).get(rule) or TEXT.get(rule) or _skill_text(rule)}"
        if rule in FOLLOW and rule not in chat.get("_hint", []) and (said or (rule in SILENT and chat[rule] == 1)):   # read_streak: the hook says it
            chat.setdefault("_hint", []).append(rule)
            day[f"hint.{rule}"] = day.get(f"hint.{rule}", 0) + 1
    for rule in uses:
        if rule in chat.get("_hint", []) and rule not in chat.get("_followed", []):
            chat.setdefault("_followed", []).append(rule)
            day[f"followed.{rule}"] = day.get(f"followed.{rule}", 0) + 1
            changed = True
    if not changed:
        return line
    _prune(entry)
    try:
        _save(doc)
    except OSError:     # a reader or another chat holds it: this count is lost, the step is not
        pass
    return line


def route_uses(tool: str, inp: dict) -> tuple:
    """Hinted routes this step runs: a shell command naming the engine, or a Skill load of the skill."""
    inp = inp if isinstance(inp, dict) else {}
    text = str(inp.get("command") or "") if tool in SHELL else str(inp.get("skill") or "") if tool == "Skill" else ""
    return tuple(rule for rule, pattern in FOLLOW.items() if text and pattern.search(text))


def _q(text: str) -> str:
    return re.sub(r"[\"\r\n]+", " ", str(text)).strip()[:160]


def route_text(rule: str, tool: str, inp: dict, rows: list[dict], seat: str, tool_id: str | None = None) -> str:
    """The hint with the runnable command for this call, '' for a rule without one (TEXT then applies)."""
    inp = inp if isinstance(inp, dict) else {}
    if rule == "free.web_direct":
        if tool == "WebSearch":
            return f"web search on Claude tokens; the free pool searches, reads and summarises at 0 Claude tokens: {ENG}distill-url.py --search \"{_q(inp.get('query') or '...')}\" --json"
        url = str(inp.get("url") or "") or next(iter(URL.findall(str(inp.get("prompt") or ""))), "<url>")
        cmd = f"{SOCIAL_READ} {url}" if SOCIAL.search(url) else f"{ENG}distill-url.py {url} --json"
        return f"page fetched on Claude tokens; the free pool reads and summarises it at 0 Claude tokens: {cmd}"
    if rule == "route.page_read":
        url = next((str((c.get("input") or {}).get("url") or "") for c in reversed(_calls_before(rows, tool_id)) if c.get("name") in BROWSER_OPEN and (c.get("input") or {}).get("url")), "") or "<url>"
        return (f"page text read into context; a public page: {ENG}distill-url.py {url} --json (0 Claude tokens); "
                f"a signed-in console: python %AI_WORKSPACE%\\_skill\\fleet-skills\\web-page-atlas\\scripts\\atlas.py lookup <site> <words> before navigating")
    if rule == "route.image_text":
        return f"image read on Claude tokens; for the text in it: python %AI_WORKSPACE%\\ai_darkhero\\line\\image_ocr.py \"{_q(inp.get('file_path'))}\" (free Gemini vision); a visual check stays a Read"
    if rule == "usage.big_result":
        return f"{TEXT[rule]}: {ENG}f1s_map.py --seat {seat or '<seat>'} --question \"...\" <paths>"
    return ""


def _skill_text(rule: str) -> str:
    return f"skill {rule.split('.', 1)[1]} reads this site signed in at 0 Claude tokens; use it before the browser"


def _yin_verdict(seat: str, session_id: str) -> str:
    """The seat's new yin-yang verdicts (f1s_yinyang.verdict_line), so no chat has to carry them by session message."""
    try:
        led = HUB / seat / "runtime" / "f1s-yinyang.jsonl"
        if not seat or not session_id or not led.is_file() or time.time() - led.stat().st_mtime > 24 * 3600:
            return ""                     # most steps: one stat, no import
        spec = importlib.util.spec_from_file_location(
            "f1s_yinyang_verdict", os.path.join(os.path.dirname(os.path.abspath(__file__)), "f1s_yinyang.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.verdict_line(seat, session_id)
    except Exception:  # noqa: BLE001 - a hook channel must never cost a step
        return ""


def step(doc: dict, seat: str, extra: tuple = ()) -> str:
    """The PostToolUse entry: never raises, costs one transcript tail, writes only when a rule fired."""
    try:
        rows = tail_rows(str(doc.get("transcript_path") or ""))
    except OSError:
        rows = []
    try:
        response = doc.get("tool_response")
        chars = len(response) if isinstance(response, str) else len(json.dumps(response, ensure_ascii=False)) if response else 0
        if doc.get("tool_name") in EDIT:    # the hook gets the whole file back from an edit; the model does not
            chars = 0
        tool, inp = str(doc.get("tool_name") or ""), doc.get("tool_input") or {}
        text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False, default=str) if response else ""
        rules = list(extra) + check(tool, inp, chars, rows, seat, doc.get("tool_use_id"), response_text=text)
        if doc.get("agent_id"):             # a subagent's steps are the delegation, whatever the transcript tail it was given says
            rules = [r for r in rules if r != "usage.fat_run"]
        edited = str((doc.get("tool_input") or {}).get("file_path") or "") if doc.get("tool_name") in EDIT else ""
        fault = code_fault(edited) if edited else ""
        if fault:
            rules.insert(0, "code.broken")
        uses = route_uses(tool, inp)
        yin = "" if doc.get("agent_id") else _yin_verdict(seat, str(doc.get("session_id") or ""))
        if not rules and not uses:
            return yin
        texts = {r: t for r in rules if r in FOLLOW and (t := route_text(r, tool, inp, rows, seat, doc.get("tool_use_id")))}
        line = note(seat, str(doc.get("session_id") or "?"), rules, texts=texts, uses=uses)
        if not fault:
            return "\n".join(x for x in (line, yin) if x)
        said = f"F1S AUDIT code.broken: {os.path.basename(edited)} {fault} - the file you just wrote does not load; fix it before the next step"
        return "\n".join(x for x in (said, line, yin) if x)       # said every time: each one is a different fault to fix
    except Exception:  # noqa: BLE001 - T1 f1s: a broken audit must never cost a step
        return ""


def counts(entry: dict, days: int = FEED_DAYS, now: float | None = None, skip: int = 0) -> collections.Counter:
    now = now or time.time()
    since = time.strftime("%Y-%m-%d", time.localtime(now - (days + skip) * 86400))
    until = time.strftime("%Y-%m-%d", time.localtime(now - skip * 86400))
    total: collections.Counter = collections.Counter()
    for day, rows in (entry.get("days") or {}).items():
        if since < day <= until:
            total.update(rows)
    return total


def _rules_only(total: collections.Counter) -> collections.Counter:
    return collections.Counter({k: n for k, n in total.items() if not k.startswith(("hint.", "followed."))})


def feedback(peek: bool = False, now: float | None = None) -> str:
    """The curator's line: rules recurring in a seat, against the week before, once a day. Empty when none recur, so it costs nothing."""
    now = now or time.time()
    doc = _load()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    if doc.get("fed_day") == today:
        return ""
    rows = []
    for seat, entry in (doc.get("seats") or {}).items():
        top = [(rule, n) for rule, n in _rules_only(counts(entry, now=now)).most_common(3) if n >= RECUR_MIN]
        left = ((doc.get("baseline") or {}).get("seats") or {}).get(seat, {}).get("rules", {}).get("closing.left_open", 0)
        if left >= 3:
            top.append(("closing.left_open", left))
        if top:
            rows.append((sum(n for _, n in top), seat, top, counts(entry, now=now, skip=FEED_DAYS)))
    if not rows:
        return ""
    rows.sort(key=lambda r: -r[0])
    parts = [f"F1S 審查（{FEED_DAYS} 天，f1s_audit.py status）："]
    for _total, seat, top, before in rows[:FEED_SEATS]:
        parts.append(f"{seat} " + "、".join(f"{rule} {n}" + (f"（上週 {before[rule]}）" if before[rule] else "") for rule, n in top) + "。")
    if not peek:
        doc["fed_day"] = today
        _save(doc)
    return " ".join(parts)[:FEED_CHARS]


def replay(path: str, seat: str, since: str, hub: Path = HUB) -> tuple[collections.Counter, int]:
    """What the rules would have said over one transcript, row by row, with the tool result each call really got."""
    rows, results = [], {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            rows.append(row)
            if row.get("type") == "user":
                for b in _blocks(row):
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        content = b.get("content")
                        results[b.get("tool_use_id")] = len(content) if isinstance(content, str) else sum(
                            len(x.get("text") or "") for x in content or [] if isinstance(x, dict) and x.get("type") == "text")
    found: collections.Counter = collections.Counter()
    steps = 0
    for i, row in enumerate(rows):
        if row.get("type") != "assistant" or (row.get("timestamp") or "") < since:
            continue
        for b in _blocks(row):
            if isinstance(b, dict) and b.get("type") == "tool_use":
                steps += 1
                found.update(check(b.get("name") or "", b.get("input") or {}, results.get(b.get("id"), 0), rows[max(0, i - 400):i + 1], seat, b.get("id"), hub))
    return found, steps


def left_open(rows: list[dict], mtime: float, now: float) -> bool:
    """Idle past IDLE_S, and the last thing said is neither a closing line nor a waiting operator's prompt."""
    if now - mtime < IDLE_S:
        return False
    for row in reversed(rows):
        if row.get("type") == "assistant":
            text = " ".join(b.get("text") or "" for b in _blocks(row) if isinstance(b, dict) and b.get("type") == "text")
            if text.strip():
                return "沒有下一步" not in text and "需要你決定" not in text
    return False


def sweep(days: int = 3, projects: Path = PROJECTS, now: float | None = None, seat_of=None) -> dict:
    now = now or time.time()
    cutoff = now - days * 86400
    since = time.strftime("%Y-%m-%dT%H:%M", time.gmtime(cutoff))
    if seat_of is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("f1s_transcript_audit_review", os.path.join(HERE, "f1s-transcript-audit.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        seat_of = mod.seat_of
    seats: dict[str, dict] = {}
    for project in glob.glob(str(projects / "*")):
        seat = seat_of(os.path.basename(project))
        for path in glob.glob(os.path.join(project, "*.jsonl")):
            try:
                mtime = os.path.getmtime(path)
                if mtime < cutoff:
                    continue
                found, steps = replay(path, seat, since)
                row = seats.setdefault(seat, {"steps": 0, "chats": 0, "rules": collections.Counter()})
                row["steps"] += steps
                row["chats"] += 1
                row["rules"].update(found)
                if left_open(tail_rows(path), mtime, now):
                    row["rules"]["closing.left_open"] += 1
            except OSError:
                continue
    doc = _load()
    doc["before"] = doc.get("baseline")
    doc["baseline"] = {"at": now, "days": days, "seats": {s: {**r, "rules": dict(r["rules"])} for s, r in seats.items()}}
    _save(doc)
    return doc["baseline"]


def status(seat: str | None = None, days: int = FEED_DAYS) -> list[str]:
    doc = _load()
    lines = [f"enabled={doc.get('enabled', True)}"]
    routes = []
    for name, entry in sorted((doc.get("seats") or {}).items()):
        if not seat or name == seat:
            total = counts(entry, days=days)
            lines.append(f"{name}: " + ", ".join(f"{rule} {n}" for rule, n in _rules_only(total).most_common()) or f"{name}: clean")
            hinted = [r for r in FOLLOW if total[f"hint.{r}"]]
            if hinted:
                routes.append(f"routes {name}: " + ", ".join(f"{r} hinted {total[f'hint.{r}']} followed {total[f'followed.{r}']}" for r in hinted))
    lines += routes
    base = doc.get("baseline") or {}
    for name, row in sorted((base.get("seats") or {}).items(), key=lambda x: -x[1]["steps"]):
        if seat and name != seat:
            continue
        top = sorted(row["rules"].items(), key=lambda x: -x[1])
        lines.append(f"baseline {name}: {row['steps']} steps, {row['chats']} chats: " + ", ".join(f"{rule} {n}" for rule, n in top))
    return lines


def main(argv=None) -> int:
    import argparse     # this file loads on every tool step
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--seat")
    s.add_argument("--days", type=int, default=FEED_DAYS)
    w = sub.add_parser("sweep")
    w.add_argument("--days", type=int, default=3)
    a = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if a.cmd == "sweep":
        sweep(a.days)
        print("\n".join(status()))
    else:
        print("\n".join(status(a.seat, a.days)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
