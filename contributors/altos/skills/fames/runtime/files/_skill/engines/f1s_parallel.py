#!/usr/bin/env python3
"""f1s_parallel.py — F1S parallel-work engine (operator 2026-11-01).

Splits a conversation's work into units that free models can finish in parallel, runs the free / local lanes
itself, leaves claude_sub / main units to the main conversation as briefs, and feeds every attempt (lane,
provider, params, latency, verified, accepted) back into one append-only ledger so the lane split adapts per
(seat, task_class, difficulty).  Every lane decision is delegated to the Lean-bound decision contract
`_lean/fames/parallel_contract.py` (admissible / accepted / escalate / choose / merge_complete / claude_tokens);
this engine never re-implements those rules.

State (F1S ⑥b: one store + one ledger, no per-run files):
  _registry/f1s-parallel/<seat>.json   {"schema", "seat", "updated", "plans": {<plan id>: plan}}
                                       plan id = sha256(seat + goal + unit titles)[:16]; plans older than
                                       7 days are dropped on the next write (reader: run/close/merge/report)
  _registry/f1s-parallel/ledger.jsonl  one row per attempt:
      {ts, t, seat, task_class, plan, unit, difficulty, lane, provider, params{max_tokens,jsonmode},
       latency_ms, verified, accepted, escalated_to[, note]}
      a `close --reject` row carries rejected=true: it cancels that unit's earlier accepted row in the
      stats (attempts unchanged), so a verifier pass the main conversation judged wrong stops counting.
  Store writes merge one plan under `<seat>.json.lock` (save_plan): concurrent `run`s on different plans
  of one seat no longer revert each other (2026-11-02, ai_metadata + ai_theater lost-update reports).

Child-conversation lane (operator 2026-11-19, 修補⑥): units carry `kind` (read/audit/mechanical/design), `files`
(owned paths/globs) and `cwd`.  plan serialises overlapping `files` (auto_deps) and snapshots them; a claude_sub unit
gets an executor by kind (station / Sonnet child / Opus child) and a ready start_session brief; close --session
records the child's transcript tokens and refuses edits inside another unit's files; close --fact k=v feeds the
merge contradiction check; merge --verify CMD --strict gives the MERGED / NOT MERGED verdict.

CLI: plan | run | close [--reject --reason] | merge | allocate | report  (exit 0 ok / 1 refused, reason printed / 2 usage).
Library: record_attempt(...) lets other F1S engines (f1s-harvest triage, f1s-evolve-tick) feed their own
free-pool calls into the same ledger.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import copy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import COMMON, ENGINES  # noqa: E402

HUB = Path(COMMON)
STORE_SCHEMA = "f1s-parallel-store/1"
LEDGER_SCHEMA = "f1s-parallel-ledger/1"
ROUTE_DAYS = 30
ROUTE_MIN = 5
PLAN_TTL_DAYS = 7
STORE_LOCK_WAIT_S = 30
STORE_LOCK_STALE_S = 60       # the lock is held only for load+merge+save, never across model calls
CREATE_NO_WINDOW = 0x08000000
VERIFY_TIMEOUT_S = 120
VERIFIER_KINDS = ("json_schema", "regex", "contains", "command")
RESERVED_MERGE_ID = "merge"
PROBE_PREFIX = "probe-"
NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
DEFAULT_MAX_TOKENS = 1500
# difficulty -> _llm.Pool task tag (mtm-api-pool-offload: what the free models are measurably good at)
TASK_TAGS = {"template": "bulk", "retrieval": "extract", "transform": "summary", "judgment": "reasoning"}
ENGINE_LANES = ("free", "local")          # lanes this engine runs itself
CLAUDE_LANES = ("claude_sub", "main")     # lanes that cost Claude tokens; the main conversation closes them
# Child-conversation lane (operator 2026-11-19, 修補⑥): a unit's `kind` picks WHO runs a claude_sub unit.  The
# lane itself stays the contract's decision (choose/escalate); kind only picks the executor inside claude_sub.
KINDS = ("read", "audit", "mechanical", "design")
CHILD_MODEL = {"read": "sonnet", "audit": "sonnet", "mechanical": "sonnet", "design": "opus"}
SNAPSHOT_MAX_FILES = 5000
SESSIONS_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "Claude" / "claude-code-sessions"
PROJECTS_DIR = Path.home() / ".claude" / "projects"

_LEDGER_LOCK = threading.Lock()
_CONTRACT = None
_REMOTE_EXEC = None


class Refused(Exception):
    """A refusal the CLI prints as `refused: ...` and exits 1 with."""


# --------------------------------------------------------------------------- paths / loading
def store_dir() -> Path:
    return Path(HUB) / "_registry" / "f1s-parallel"


def store_path(seat: str) -> Path:
    return store_dir() / f"{seat}.json"


def ledger_path() -> Path:
    return store_dir() / "ledger.jsonl"


def contract_path() -> Path:
    return Path(HUB) / "_lean" / "fames" / "parallel_contract.py"


def _load_by_path(name: str, path: Path):
    if not path.is_file():
        raise Refused(f"missing module {path}")
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def contract():
    """The decision contract (Lean-bound).  Tests inject a fake through `_CONTRACT`."""
    global _CONTRACT
    if _CONTRACT is None:
        p = contract_path()
        if not p.is_file():
            raise Refused(f"decision contract missing: {p} (sibling _lean/fames/parallel_contract.py not installed)")
        _CONTRACT = _load_by_path("parallel_contract", p)
    return _CONTRACT


def remote_exec():
    global _REMOTE_EXEC
    if _REMOTE_EXEC is None:
        _REMOTE_EXEC = _load_by_path("claude_remote_exec", Path(ENGINES) / "claude-remote-exec.py")
    return _REMOTE_EXEC


def make_pool():
    """A live _llm.Pool (free providers only; keys stay inside _llm).  Tests replace this factory."""
    import _llm  # noqa: WPS433 - lazy: the matrix is only needed for plan --auto / run
    return _llm.Pool()


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts or _now()))


def _check_name(kind: str, value) -> str:
    if not isinstance(value, str) or not NAME_RE.fullmatch(value):
        raise Refused(f"invalid {kind} {value!r} (allowed: letters, digits, _ . - ; 1-64 chars)")
    return value


# --------------------------------------------------------------------------- store
def load_store(seat: str) -> dict:
    p = store_path(seat)
    if not p.is_file():
        return {"schema": STORE_SCHEMA, "seat": seat, "updated": None, "plans": {}}
    try:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise Refused(f"store unreadable: {p} ({type(exc).__name__})")
    if not isinstance(doc, dict) or not isinstance(doc.get("plans"), dict):
        raise Refused(f"store malformed: {p}")
    doc.setdefault("schema", STORE_SCHEMA)
    doc.setdefault("seat", seat)
    return doc


def save_store(seat: str, doc: dict, now: float | None = None) -> Path:
    now = now or _now()
    cutoff = now - PLAN_TTL_DAYS * 86400
    doc["plans"] = {pid: pl for pid, pl in doc["plans"].items()
                    if float((pl or {}).get("created_ts") or 0) >= cutoff}
    doc["updated"] = _iso(now)
    d = store_dir()
    d.mkdir(parents=True, exist_ok=True)
    target = store_path(seat)
    fd, tmp = tempfile.mkstemp(prefix="tmp", suffix=".json", dir=str(d))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, target)  # retention: read back by allocate/report; plans older than 7 days are dropped from the store on the next write
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


@contextlib.contextmanager
def _store_lock(seat: str):
    """Cross-process lock around one load+merge+save (O_EXCL file, stale-broken)."""
    d = store_dir()
    d.mkdir(parents=True, exist_ok=True)
    lock, deadline = str(store_path(seat)) + ".lock", time.time() + STORE_LOCK_WAIT_S
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except OSError:
            try:
                if time.time() - os.path.getmtime(lock) > STORE_LOCK_STALE_S:   # a writer died holding it
                    os.remove(lock)
                    continue
            except OSError:
                continue
            if time.time() > deadline:
                raise Refused(f"store lock held: {lock}")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass


def save_plan(seat: str, plan: dict) -> Path:
    """Re-load the store under the lock and replace only this plan: a concurrent run on another plan survives."""
    with _store_lock(seat):
        doc = load_store(seat)
        doc["plans"][plan["id"]] = plan
        return save_store(seat, doc)


def get_plan(seat: str, plan_id: str) -> tuple[dict, dict]:
    doc = load_store(seat)
    plan = doc["plans"].get(plan_id)
    if not plan:
        raise Refused(f"no plan {plan_id!r} for seat {seat!r} in {store_path(seat)}")
    return doc, plan


def plan_id_for(seat: str, goal: str, titles: list[str]) -> str:
    h = hashlib.sha256("\n".join([seat, goal] + list(titles)).encode("utf-8"))
    return h.hexdigest()[:16]


# --------------------------------------------------------------------------- ledger
def append_ledger(row: dict) -> dict:
    row.setdefault("schema", LEDGER_SCHEMA)
    d = store_dir()
    d.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, ensure_ascii=False, sort_keys=True)
    with _LEDGER_LOCK:
        with open(ledger_path(), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    return row


def ledger_rows(seat: str | None = None, since: float | None = None):
    p = ledger_path()
    if not p.is_file():
        return
    with open(p, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if seat and row.get("seat") != seat:
                continue
            if since is not None and float(row.get("t") or 0) < since:
                continue
            yield row


def stats_from_ledger(seat: str, task_class: str, difficulty: str, days: int | None = None) -> dict:
    """{lane: (attempts, accepted)} for one (seat, task_class, difficulty): the contract's `choose` input."""
    since = _now() - days * 86400 if days else None
    stats: dict[str, list[int]] = {}
    for row in ledger_rows(seat, since):
        if row.get("task_class") != task_class or row.get("difficulty") != difficulty:
            continue
        if task_class.startswith(PROBE_PREFIX):   # a test of the pipeline, with deliberate failures, is no track record
            continue
        lane = row.get("lane")
        if not isinstance(lane, str):
            continue
        s = stats.setdefault(lane, [0, 0])
        if row.get("rejected") is True:       # close --reject: cancels that unit's accepted row, not a new attempt
            s[1] = max(0, s[1] - 1)
            continue
        s[0] += 1
        s[1] += 1 if row.get("accepted") is True else 0
    return {lane: (n, a) for lane, (n, a) in stats.items()}


def record_attempt(seat: str, task_class: str, difficulty: str, lane: str, *, provider: str = "unknown",
                   params: dict | None = None, latency_ms: int | float | None = None, verified: bool = False,
                   plan: str = "", unit: str = "", escalated_to: str | None = None, note: str | None = None) -> dict:
    """Append one attempt row (same schema as `run`) and return it.  Other F1S engines call this after their own
    free-pool calls so the allocator learns from the real F1S pipeline.  accepted = contract.accepted(lane,
    difficulty, has_verifier=True, verified); escalated_to defaults to contract.escalate(...) when not accepted.
    Raises ValueError on a lane / difficulty the contract does not know (fail closed, never a silent row)."""
    c = contract()
    if lane not in c.LANES:
        raise ValueError(f"unknown lane {lane!r}; contract lanes {list(c.LANES)}")
    if difficulty not in c.DIFFICULTIES:
        raise ValueError(f"unknown difficulty {difficulty!r}; contract difficulties {list(c.DIFFICULTIES)}")
    verified = bool(verified)
    accepted = bool(c.accepted(lane, difficulty, True, verified))
    if escalated_to is None and not accepted:
        escalated_to = c.escalate(lane, difficulty, True, verified)
    row = {"ts": _iso(), "t": _now(), "seat": str(seat), "task_class": str(task_class or "general"),
           "plan": str(plan or ""), "unit": str(unit or ""), "difficulty": difficulty, "lane": lane,
           "provider": str(provider or "unknown"),
           "params": {"max_tokens": (params or {}).get("max_tokens"), "jsonmode": bool((params or {}).get("jsonmode", False))},
           "latency_ms": None if latency_ms is None else int(latency_ms), "verified": verified, "accepted": accepted,
           "escalated_to": escalated_to}
    if note:
        row["note"] = str(note)[:200]
    return append_ledger(row)


# --------------------------------------------------------------------------- units / plan validation
def _validate_verifier(v, unit_id: str):
    if v is None:
        return None
    if not isinstance(v, dict) or v.get("kind") not in VERIFIER_KINDS:
        raise Refused(f"unit {unit_id!r}: verifier.kind must be one of {VERIFIER_KINDS}")
    k = v["kind"]
    if k == "json_schema":
        req = v.get("required")
        if req is None and isinstance(v.get("schema"), dict):
            req = v["schema"].get("required")
        if not isinstance(req, list) or not req or not all(isinstance(x, str) for x in req):
            raise Refused(f"unit {unit_id!r}: json_schema verifier needs a non-empty `required` list")
    elif k == "regex":
        pat = v.get("pattern")
        if not isinstance(pat, str) or not pat:
            raise Refused(f"unit {unit_id!r}: regex verifier needs `pattern`")
        try:
            re.compile(pat)
        except re.error as exc:
            raise Refused(f"unit {unit_id!r}: bad regex ({exc})")
        if v.get("mode", "search") not in ("search", "fullmatch"):
            raise Refused(f"unit {unit_id!r}: regex mode must be search|fullmatch")
    elif k == "contains":
        items = v.get("all")
        if not isinstance(items, list) or not items or not all(isinstance(x, str) and x for x in items):
            raise Refused(f"unit {unit_id!r}: contains verifier needs a non-empty `all` list of strings")
    elif k == "command":
        argv = v.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
            raise Refused(f"unit {unit_id!r}: command verifier needs a non-empty `argv` list")
    return v


def validate_units(raw_units, *, allow_merge: bool = False) -> list[dict]:
    """Fail closed: every field checked against the contract; an unknown difficulty rejects the whole plan."""
    c = contract()
    if not isinstance(raw_units, list) or not raw_units:
        raise Refused("units must be a non-empty list")
    units, ids = [], set()
    for raw in raw_units:
        if not isinstance(raw, dict):
            raise Refused("every unit must be an object")
        uid = _check_name("unit id", raw.get("id"))
        if uid in ids:
            raise Refused(f"duplicate unit id {uid!r}")
        if uid == RESERVED_MERGE_ID and not allow_merge:
            raise Refused(f"unit id {RESERVED_MERGE_ID!r} is reserved for the final merge unit")
        ids.add(uid)
        diff = raw.get("difficulty")
        if diff not in c.DIFFICULTIES:
            raise Refused(f"unit {uid!r}: unknown difficulty {diff!r} (contract: {list(c.DIFFICULTIES)}); plan rejected")
        title = raw.get("title")
        if not isinstance(title, str) or not title.strip():
            raise Refused(f"unit {uid!r}: title required")
        prompt = raw.get("prompt")
        if uid != RESERVED_MERGE_ID and (not isinstance(prompt, str) or not prompt.strip()):
            raise Refused(f"unit {uid!r}: prompt required")
        deps = raw.get("deps") or []
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            raise Refused(f"unit {uid!r}: deps must be a list of unit ids")
        if uid in deps:
            raise Refused(f"unit {uid!r} depends on itself")
        files = raw.get("files") or []
        if not isinstance(files, list) or not all(isinstance(f, str) and f.strip() for f in files):
            raise Refused(f"unit {uid!r}: files must be a list of owned paths/globs")
        kind = raw.get("kind")
        if kind is not None and kind not in KINDS:
            raise Refused(f"unit {uid!r}: unknown kind {kind!r} (kinds: {list(KINDS)})")
        ucwd = raw.get("cwd")
        if ucwd is not None and (not isinstance(ucwd, str) or not ucwd.strip()):
            raise Refused(f"unit {uid!r}: cwd must be a path string")
        history = raw.get("history")
        if history is True:
            # EoCC vs SAC (NVIDIA "You Don't Need Long Context", 2026-11-03, coin-flip case): a unit that must recall
            # early raw history cannot run in a fresh single-action context unless that history is an external file.
            raise Refused(f"unit {uid!r}: needs early history -> keep it in the yang chat (EoCC) "
                          "or pass history as a list of raw-history files the fresh context can grep (SAC)")
        if history is not None and (not isinstance(history, list) or not all(isinstance(h, str) and h.strip() for h in history)):
            raise Refused(f"unit {uid!r}: history must be true or a list of raw-history file paths")
        units.append({"id": uid, "title": title.strip(), "difficulty": diff, "history": [h.strip() for h in history or []],
                      "verifier": _validate_verifier(raw.get("verifier"), uid), "prompt": (prompt or "").strip(),
                      "deps": list(dict.fromkeys(deps)), "files": [f.strip() for f in files], "kind": kind,
                      "cwd": ucwd.strip() if ucwd else None})
    for u in units:
        for d in u["deps"]:
            if d not in ids:
                raise Refused(f"unit {u['id']!r}: unknown dependency {d!r}")
    _topo_order(units)  # cycles refuse
    return units


def _topo_order(units: list[dict]) -> list[str]:
    done, order, by_id = set(), [], {u["id"]: u for u in units}
    remaining = set(by_id)
    while remaining:
        ready = sorted(uid for uid in remaining if all(d in done for d in by_id[uid]["deps"]))
        if not ready:
            raise Refused(f"dependency cycle among {sorted(remaining)}")
        for uid in ready:
            done.add(uid)
            order.append(uid)
            remaining.discard(uid)
    return order


def add_merge_unit(units: list[dict]) -> list[dict]:
    """ALWAYS last: {"id":"merge","difficulty":"judgment","lane":"main"} depending on every other unit."""
    others = [u["id"] for u in units if u["id"] != RESERVED_MERGE_ID]
    units = [u for u in units if u["id"] != RESERVED_MERGE_ID]
    units.append({"id": RESERVED_MERGE_ID, "title": "consolidate every unit into the conversation's result",
                  "difficulty": "judgment", "verifier": None, "lane": "main",
                  "prompt": "Read every accepted unit result, resolve conflicts, and write the consolidated result.",
                  "deps": others})
    return units


# --------------------------------------------------------------------------- file ownership
def _norm(p: str, base: str | None = None) -> str:
    q = p.replace("\\", "/")
    if base and not re.match(r"^([A-Za-z]:)?/", q):
        q = base.replace("\\", "/").rstrip("/") + "/" + q
    return os.path.normcase(os.path.normpath(q)).replace("\\", "/")


def _is_glob(p: str) -> bool:
    return any(ch in p for ch in "*?[")


def _match(path: str, pattern: str) -> bool:
    """path (normalised file) inside pattern (normalised path, directory or glob)."""
    import fnmatch
    if _is_glob(pattern):
        return fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, pattern.rstrip("/") + "/*")
    return path == pattern or path.startswith(pattern.rstrip("/") + "/")


def _patterns_overlap(a: str, b: str) -> bool:
    if _match(a, b) or _match(b, a):
        return True
    if _is_glob(a) or _is_glob(b):       # two globs: compare their fixed directory prefixes (conservative)
        pa = re.split(r"[*?\[]", a, 1)[0]
        pb = re.split(r"[*?\[]", b, 1)[0]
        return pa.startswith(pb) or pb.startswith(pa)
    return False


def _owned(unit: dict, base: str | None) -> list[str]:
    return [_norm(f, unit.get("cwd") or base) for f in unit.get("files") or []]


def _units_overlap(a: dict, b: dict, base: str | None) -> list[tuple[str, str]]:
    return [(x, y) for x in _owned(a, base) for y in _owned(b, base) if _patterns_overlap(x, y)]


def _ancestors(units: list[dict]) -> dict[str, set[str]]:
    by_id = {u["id"]: u for u in units}
    memo: dict[str, set[str]] = {}

    def anc(uid: str) -> set[str]:
        if uid not in memo:
            memo[uid] = set()
            for d in by_id[uid]["deps"]:
                memo[uid] |= {d} | anc(d)
        return memo[uid]
    for u in units:
        anc(u["id"])
    return memo


def serialize_overlaps(units: list[dict], base: str | None) -> list[dict]:
    """Two units that could be ready together and own overlapping files must not run concurrently: the later
    one (plan order) gains a dep on the earlier one.  Returns the added deps (printed by `plan`)."""
    added = []
    for j, b in enumerate(units):
        for a in units[:j]:
            anc = _ancestors(units)
            if a["id"] in anc[b["id"]] or b["id"] in anc[a["id"]]:
                continue
            hits = _units_overlap(a, b, base)
            if hits:
                b["deps"].append(a["id"])
                added.append({"unit": b["id"], "now_after": a["id"], "overlap": [f"{x} ~ {y}" for x, y in hits[:3]]})
    _topo_order(units)
    return added


def _expand(pattern: str) -> list[str]:
    import glob as _glob
    if _is_glob(pattern):
        return [_norm(p) for p in _glob.glob(pattern, recursive=True) if os.path.isfile(p)]
    if os.path.isfile(pattern):
        return [_norm(pattern)]
    if os.path.isdir(pattern):
        out = []
        for root, dirs, files in os.walk(pattern):
            dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__")]
            out.extend(_norm(os.path.join(root, f)) for f in files)
            if len(out) > SNAPSHOT_MAX_FILES:
                break
        return out
    return []


def _snapshot(units: list[dict], base: str | None) -> dict[str, list[int]]:
    snap: dict[str, list[int]] = {}
    for u in units:
        for pat in _owned(u, base):
            for f in _expand(pat):
                if len(snap) >= SNAPSHOT_MAX_FILES:
                    return snap
                try:
                    st = os.stat(f)
                    snap[f] = [st.st_mtime_ns, st.st_size]
                except OSError:
                    continue
    return snap


def _changed_since(snap: dict, units: list[dict], base: str | None) -> list[str]:
    now = _snapshot(units, base)
    changed = [f for f, v in now.items() if snap.get(f) != v]
    changed += [f for f in snap if f not in now]          # deleted
    return sorted(set(changed))


# --------------------------------------------------------------------------- child conversations
def executor_for(unit: dict) -> dict | None:
    """Who runs a claude_sub unit, from its kind: station (bounded mechanical in one cwd, <50K headless) or a
    child conversation on Sonnet (read/audit/mechanical) / Opus (design).  None for any other lane."""
    if unit.get("lane") != "claude_sub" or unit.get("id") == RESERVED_MERGE_ID:
        return None
    kind = unit.get("kind")
    if kind == "mechanical" and unit.get("cwd") and unit.get("verifier") and unit["verifier"].get("kind") == "command":
        return {"executor": "station", "model": "sonnet"}
    if kind in CHILD_MODEL:
        return {"executor": "child", "model": CHILD_MODEL[kind]}
    return {"executor": "child", "model": "opus" if unit.get("difficulty") == "judgment" else "sonnet"}


def _done_text(unit: dict) -> str:
    v = unit.get("verifier")
    if not v:
        return "an evidence file a verifier can open (test output, report or diff) with the result"
    if v["kind"] == "command":
        return "`" + " ".join(v["argv"]) + "` exits 0"
    return f"the result passes the {v['kind']} verifier {json.dumps(v, ensure_ascii=False)}"


def _start_session_brief(seat: str, plan_id: str, unit: dict, base: str | None) -> dict:
    ex = executor_for(unit) or {"executor": "child", "model": "sonnet"}
    cwd = unit.get("cwd") or base or os.getcwd()
    files = unit.get("files") or []
    close = (f"python {Path(__file__).resolve().as_posix()} close --seat {seat} --plan {plan_id} --unit {unit['id']} "
             f"--evidence <PATH> --session <local_id> [--fact key=value ...]")
    prompt = "\n".join([
        unit["prompt"], "",
        f"Owned files (touch only these; read anything): {', '.join(files) if files else '(none: read-only, change no file)'}",
        f"Done = {_done_text(unit)}.",
        "Report: the evidence paths, the before/after numbers, and every load-bearing fact as key=value lines "
        "(the main conversation passes them to `close --fact`; the same key with another value in a sibling unit fails the merge).",
        "State card, not a diary: keep verified facts apart from unverified guesses, and list the dead ends you tried.",
        "Do not commit, push, switch branches or edit files outside the owned list.",
    ] + ([f"Raw history (grep the part you need; never load it whole): {', '.join(unit['history'])}"]
         if unit.get("history") else []))
    out = {"title": unit["title"][:58], "model": ex["model"], "cwd": cwd, "owned_files": files,
           "done": _done_text(unit), "prompt": prompt, "context": "fresh", "context_mode": "SAC", "close_with": close,
           "run_as": "Agent subagent in this chat (progress shows in its task list); a child chat one tier down (f1s_tiers.py: main -> Opus -> Sonnet, operator 2026-12-12) only when the unit needs its own long context, archived once reported"}
    if ex["executor"] == "station":
        out["station_cmd"] = (f"python {(Path(ENGINES) / 'f1s_station.py').as_posix()} run --cwd {cwd} --model {ex['model']} "
                              f"--prompt-file <brief.txt> --verifier \"{' '.join(unit['verifier']['argv'])}\" --json")
    return out


def _brief(seat: str, plan_id: str, unit: dict, base: str | None = None) -> dict:
    b = {"unit": unit["id"], "title": unit["title"], "difficulty": unit["difficulty"], "lane": unit.get("lane"),
         "prompt": unit["prompt"], "verifier": unit.get("verifier"), "deps": unit["deps"],
         "kind": unit.get("kind"), "files": unit.get("files") or [],
         "close_with": f"python {Path(__file__).name} close --seat {seat} --plan {plan_id} --unit {unit['id']} --evidence <PATH>"}
    ex = executor_for(unit)
    if ex:
        b["executor"] = ex["executor"]
        b["start_session"] = _start_session_brief(seat, plan_id, unit, base)
    return b


def build_plan(seat: str, goal: str, task_class: str, units: list[dict], base: str | None = None) -> dict:
    c = contract()
    base = base or os.getcwd()
    auto_deps = serialize_overlaps(units, base)
    units = add_merge_unit(units)
    pid = plan_id_for(seat, goal, [u["title"] for u in units])
    for u in units:
        has_verifier = u.get("verifier") is not None
        if u["id"] == RESERVED_MERGE_ID:
            lane = "main"
        else:
            lane = c.choose(u["difficulty"], has_verifier, stats_from_ledger(seat, task_class, u["difficulty"]))
            if lane not in c.LANES:
                raise Refused(f"contract.choose returned unknown lane {lane!r}")
        u.setdefault("files", [])
        u.setdefault("kind", None)
        u.setdefault("cwd", None)
        u.update(lane=lane, lane_used=None, status="pending", result=None, verified=False, accepted=False,
                 attempts=0)
        u["brief"] = _brief(seat, pid, u, base) if lane in CLAUDE_LANES else None
    now = _now()
    return {"id": pid, "seat": seat, "goal": goal, "task_class": task_class, "created_ts": now, "created": _iso(now),
            "units": units, "pfkt_graph": None, "base": base, "auto_deps": auto_deps,
            "snapshot": _snapshot(units, base)}


def plan_view(plan: dict) -> dict:
    return {"plan": plan["id"], "seat": plan["seat"], "task_class": plan["task_class"], "goal": plan["goal"],
            "created": plan["created"],
            "lanes": {u["id"]: u["lane"] for u in plan["units"]},
            "units": [{k: u.get(k) for k in ("id", "title", "difficulty", "lane", "status", "deps", "kind", "files")}
                      for u in plan["units"]],
            "auto_deps": plan.get("auto_deps") or [],
            "snapshot_files": len(plan.get("snapshot") or {}),
            "briefs": [u["brief"] for u in plan["units"] if u.get("brief")]}


# --------------------------------------------------------------------------- --auto: free pool proposes the units
AUTO_SCHEMA_TEXT = json.dumps({
    "units": [{"id": "slug_1_to_64_chars", "title": "short title", "difficulty": "template|retrieval|transform|judgment",
               "verifier": {"kind": "json_schema|regex|contains", "required": ["key"], "pattern": "regex", "all": ["text"]},
               "prompt": "complete self-contained instruction for a free model", "deps": ["id of a unit this one needs"]}]},
    ensure_ascii=False)


def _parse_json(text: str):
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`").strip()
        if t[:4].lower() == "json":
            t = t[4:].strip()
    try:
        return json.loads(t)
    except ValueError:
        pass
    for a, b in (("{", "}"), ("[", "]")):
        i, j = t.find(a), t.rfind(b)
        if 0 <= i < j:
            try:
                return json.loads(t[i:j + 1])
            except ValueError:
                continue
    return None


def propose_units(task_text: str, pool=None) -> list[dict]:
    """Ask the free pool (task tag `extract`, jsonmode) for units; validated by validate_units (fail closed)."""
    pool = pool or make_pool()
    c = contract()
    msgs = [{"role": "system", "content":
             "You split a task into independent work units for small free models. Answer with ONE JSON object and "
             "nothing else, exactly this shape: " + AUTO_SCHEMA_TEXT + ". Rules: difficulty must be one of "
             + ", ".join(c.DIFFICULTIES) + "; use 'judgment' only for decisions that need the main conversation; every "
             "non-judgment unit MUST carry a verifier (json_schema with required keys, regex, or contains); verifier may be "
             "null only for judgment; never emit a unit with id 'merge'; 2 to 8 units."},
            {"role": "user", "content": task_text}]
    out = pool.chat_for("extract", msgs, jsonmode=True, max_tokens=DEFAULT_MAX_TOKENS)
    if not isinstance(out, str) or out.startswith("__ERR__"):
        raise Refused(f"free pool could not propose units: {(out or '')[:160]}")
    data = _parse_json(out)
    raw = data.get("units") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        raise Refused("free pool answer had no `units` list")
    return validate_units(raw)


# --------------------------------------------------------------------------- verifiers
_JSON_TYPES = {"string": str, "number": (int, float), "integer": int, "boolean": bool, "array": list, "object": dict,
               "null": type(None)}


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        import psutil
        for child in psutil.Process(proc.pid).children(recursive=True):
            try:
                child.kill()
            except psutil.Error:
                pass
    except Exception:  # noqa: BLE001 - psutil missing or tree gone; the direct kill still runs
        pass
    proc.kill()
    try:
        proc.communicate(timeout=10)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass


def _quotes_in_source(data: dict, verifier: dict, source: str) -> tuple[bool, str]:
    """verifier["quote_key"]: every item must carry a substring of the unit's own prompt (whitespace and case ignored).
    A JSON shape check cannot see an invented fact; this one can. operator 2026-11-02 run: 20 of 20 quotes held."""
    key = verifier["quote_key"]
    rows = data.get(verifier.get("items_key") or "items")
    if not isinstance(rows, list) or not rows:
        return False, "no items to check quotes on"
    norm = lambda text: re.sub(r"\s+", "", str(text or "")).lower()  # noqa: E731
    haystack = norm(source)
    missing = [str(r.get(key))[:40] for r in rows if not isinstance(r, dict) or not norm(r.get(key)) or norm(r.get(key)) not in haystack]
    return (True, f"json_schema ok; {len(rows)} quotes found in source") if not missing else (False, f"{len(missing)} quotes not in source: {missing[:2]}")


def verify_output(verifier: dict | None, output: str, source: str = "") -> tuple[bool, str]:
    """(verified, note).  No verifier -> (False, "no verifier"): only the contract decides what that means."""
    if verifier is None:
        return False, "no verifier"
    kind = verifier.get("kind")
    out = output or ""
    try:
        if kind == "json_schema":
            data = _parse_json(out)
            if not isinstance(data, dict):
                return False, "not a JSON object"
            req = verifier.get("required")
            schema = verifier.get("schema") if isinstance(verifier.get("schema"), dict) else {}
            if req is None:
                req = schema.get("required") or []
            missing = [k for k in req if k not in data]
            if missing:
                return False, f"missing keys {missing}"
            types = verifier.get("types") or {k: (v or {}).get("type") for k, v in (schema.get("properties") or {}).items()}
            for k, tname in (types or {}).items():
                if k in data and tname in _JSON_TYPES:
                    want = _JSON_TYPES[tname]
                    val = data[k]
                    if tname in ("number", "integer") and isinstance(val, bool):
                        return False, f"key {k!r} is bool, wanted {tname}"
                    if not isinstance(val, want):
                        return False, f"key {k!r} is {type(val).__name__}, wanted {tname}"
            if verifier.get("quote_key"):
                return _quotes_in_source(data, verifier, source)
            return True, "json_schema ok"
        if kind == "regex":
            rx = re.compile(verifier["pattern"], re.DOTALL)
            hit = rx.fullmatch(out.strip()) if verifier.get("mode", "search") == "fullmatch" else rx.search(out)
            return (True, "regex ok") if hit else (False, "regex did not match")
        if kind == "contains":
            missing = [s for s in verifier["all"] if s not in out]
            return (True, "contains ok") if not missing else (False, f"missing {missing[:3]}")
        if kind == "command":
            return _verify_command(verifier["argv"], out)
    except Exception as exc:  # noqa: BLE001 - a broken verifier is a failed verification, never a crash
        return False, f"verifier error {type(exc).__name__}"
    return False, f"unknown verifier kind {kind!r}"


def _verify_command(argv: list[str], output: str) -> tuple[bool, str]:
    fd, tmp = tempfile.mkstemp(prefix="f1s-parallel-", suffix=".out")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(output)
        proc = subprocess.Popen(list(argv) + [tmp], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                creationflags=CREATE_NO_WINDOW)
        try:
            _out, err = proc.communicate(timeout=VERIFY_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            return False, f"command timeout {VERIFY_TIMEOUT_S}s"
        if proc.returncode == 0:
            return True, "command exit 0"
        return False, f"command exit {proc.returncode}: {(err or '')[-120:]}"
    except OSError as exc:
        return False, f"command spawn {type(exc).__name__}"
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# --------------------------------------------------------------------------- run
def task_tag_for(difficulty: str, verifier: dict | None = None) -> str:
    if verifier and verifier.get("kind") == "json_schema":
        return "extract"
    return TASK_TAGS.get(difficulty, "summary")


def _route_name(provider, model) -> str | None:
    """The TASK_ROUTES spelling of what answered, so a ledger row can rank that route."""
    if provider == "omniroute" and model:
        return f"omniroute:{model}"
    if provider == "nvidia-nim" and model:
        return f"nvidia:{model}"
    return provider or None


def route_stats(seat: str, task_class: str, days: int = ROUTE_DAYS) -> dict[str, list[int]]:
    """{route: [attempts, accepted]} for this seat and task class; where the seat has too few rows for a route, every seat's."""
    own: dict[str, list[int]] = {}
    fleet: dict[str, list[int]] = {}
    for row in ledger_rows(None, _now() - days * 86400):
        route = (row.get("params") or {}).get("route") if isinstance(row.get("params"), dict) else None
        if not route or row.get("task_class") != task_class:
            continue
        for tally, wanted in ((own, row.get("seat") == seat), (fleet, True)):
            if wanted:
                s = tally.setdefault(route, [0, 0])
                s[0] += 1
                s[1] += row.get("accepted") is True
    return {route: own[route] if own.get(route, [0])[0] >= ROUTE_MIN else s for route, s in fleet.items()}


def ranked_routes(routes: list[str], stats: dict[str, list[int]]) -> list[str]:
    """Best measured first; an unmeasured route counts as even, which is how a new model gets tried. Stable, so with no
    measurement the probed order in _llm stands."""
    def rate(route: str) -> float:
        n, ok = stats.get(route, (0, 0))
        return ok / n if n >= ROUTE_MIN else 0.5
    return sorted(routes, key=lambda route: -rate(route))


def _pool_call(pool, lane: str, unit: dict, seat: str | None = None, task_class: str | None = None) -> tuple[str, str, dict, str | None]:
    """One free/local call.  Returns (output, provider, params, note)."""
    verifier = unit.get("verifier")
    jsonmode = bool(verifier and verifier.get("kind") == "json_schema")
    params = {"max_tokens": DEFAULT_MAX_TOKENS, "jsonmode": jsonmode}
    msgs = [{"role": "user", "content": unit["prompt"]}]
    note = None
    if lane == "local":
        enabled = getattr(pool, "_local_enabled", None)
        if callable(enabled) and enabled() and hasattr(pool, "chat_via"):
            out = pool.chat_via("ollama", msgs, jsonmode=jsonmode, max_tokens=DEFAULT_MAX_TOKENS)
            return out, "ollama", params, None
        note = "local route unavailable (no cpu_only ollama in _llm); ran on the free pool"
    tag = task_tag_for(unit["difficulty"], verifier)
    routes = getattr(pool, "TASK_ROUTES", {}).get(tag)
    if routes and seat:
        order = ranked_routes(routes, route_stats(seat, task_class or "general"))
        if order != routes:      # a copy: workers share the pool, and each needs its own order and last_provider
            pool = copy.copy(pool)
            pool.TASK_ROUTES = {**pool.TASK_ROUTES, tag: order}
    out = pool.chat_for(tag, msgs, jsonmode=jsonmode, max_tokens=DEFAULT_MAX_TOKENS)
    provider = getattr(pool, "last_provider", None) or "unknown"   # _llm.Pool.chat_for does not expose its route
    route = _route_name(getattr(pool, "last_provider", None), getattr(pool, "last_model", None))
    if route:
        params["route"] = route
    return out, str(provider), params, note


def _claude_call(seat: str, unit: dict) -> tuple[str, str, dict, str | None]:
    text, err = remote_exec().run_local(unit["prompt"], seat, None, lane="auto")
    m = re.match(r"\[runtime=claude_local lane=(\w+)", text or "")
    provider = f"claude_local:{m.group(1)}" if m else "claude_local"
    if err:
        return f"__ERR__ {err}", provider, {"max_tokens": None, "jsonmode": False}, None
    return text or "", provider, {"max_tokens": None, "jsonmode": False}, None


def run_unit(plan: dict, unit: dict, pool, claude_mode: str) -> list[dict]:
    """Attempt a unit up the contract's ladder inside one call.  Returns the ledger rows written."""
    c = contract()
    seat, pid, tc = plan["seat"], plan["id"], plan["task_class"]
    diff, has_verifier = unit["difficulty"], unit.get("verifier") is not None
    lane = unit.get("lane_used") if unit.get("status") == "pending" and unit.get("lane_used") in c.LANES else unit["lane"]
    rows: list[dict] = []
    while lane:
        if lane in ENGINE_LANES and not c.admissible(lane, diff, has_verifier):
            # the contract refuses this lane for this unit (e.g. judgment, or no verifier): climb without a call
            unit["note"] = f"contract refused lane {lane!r} for {diff} (verifier={has_verifier})"
            lane = c.next_lane(lane)
            continue
        if lane == "main" or (lane == "claude_sub" and claude_mode != "headless"):
            unit.update(lane=lane, status="awaiting_claude", brief=_brief(seat, pid, {**unit, "lane": lane}, plan.get("base")))
            break
        t0 = _now()
        if lane in ENGINE_LANES:
            out, provider, params, note = _pool_call(pool, lane, unit, seat, tc)
        else:  # claude_sub headless
            out, provider, params, note = _claude_call(seat, unit)
        latency = int((_now() - t0) * 1000)
        failed = not isinstance(out, str) or out.startswith("__ERR__")
        verified, vnote = (False, (out or "")[:120]) if failed else verify_output(unit.get("verifier"), out, unit.get("prompt") or "")
        accepted = bool(c.accepted(lane, diff, has_verifier, verified))
        escalated_to = None if accepted else c.escalate(lane, diff, has_verifier, verified)
        row = {"ts": _iso(), "t": _now(), "seat": seat, "task_class": tc, "plan": pid, "unit": unit["id"],
               "difficulty": diff, "lane": lane, "provider": provider, "params": params, "latency_ms": latency,
               "verified": bool(verified), "accepted": accepted, "escalated_to": escalated_to}
        if note:
            row["note"] = note
        rows.append(append_ledger(row))
        unit["attempts"] = int(unit.get("attempts") or 0) + 1
        unit["verify_note"] = vnote
        if accepted:
            unit.update(lane_used=lane, status="accepted", result=out, verified=True, accepted=True, brief=None)
            break
        if lane == "claude_sub" and not failed and not has_verifier:
            # Claude answered but nothing can verify it here: the main conversation closes it with evidence
            unit.update(lane=lane, lane_used=lane, status="awaiting_claude", result=out,
                        brief=_brief(seat, pid, {**unit, "lane": lane}, plan.get("base")))
            break
        unit.update(lane_used=lane, result=out if not failed else None, verified=False, accepted=False)
        lane = escalated_to
        if lane is None:
            unit["status"] = "rejected"
        else:
            unit["lane"] = lane
    return rows


def _ready_units(plan: dict) -> list[dict]:
    done = {u["id"] for u in plan["units"] if u.get("status") == "accepted"}
    return [u for u in plan["units"] if u.get("status") == "pending" and all(d in done for d in u["deps"])]


def run_plan(seat: str, plan_id: str, workers: int = 4, claude_mode: str = "brief", pool=None) -> dict:
    doc, plan = get_plan(seat, plan_id)
    pool_box = {"pool": pool}

    def the_pool():
        if pool_box["pool"] is None:
            pool_box["pool"] = make_pool()
        return pool_box["pool"]

    rows_total = 0
    for _round in range(len(plan["units"]) + 1):
        ready = _ready_units(plan)
        if not ready:
            break
        batch = []
        for u in ready:
            if u["lane"] == "main" or (u["lane"] == "claude_sub" and claude_mode != "headless"):
                u.update(status="awaiting_claude", brief=_brief(seat, plan_id, u, plan.get("base")))
            else:
                batch.append(u)
        if not batch:
            save_plan(seat, plan)
            break
        p = the_pool() if any(u["lane"] in ENGINE_LANES for u in batch) or claude_mode == "headless" else None
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers or 1), len(batch)))) as ex:
            for rows in ex.map(lambda u: run_unit(plan, u, p, claude_mode), batch):
                rows_total += len(rows)
        save_plan(seat, plan)
    save_plan(seat, plan)
    return {"plan": plan_id, "seat": seat, "ledger_rows": rows_total,
            "units": [{k: u.get(k) for k in ("id", "title", "lane", "lane_used", "status", "verified", "accepted", "attempts", "verify_note")}
                      for u in plan["units"]],
            "briefs": [u["brief"] for u in plan["units"] if u.get("brief") and u.get("status") == "awaiting_claude"]}


# --------------------------------------------------------------------------- close / merge
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def _session_meta(local_id: str) -> dict | None:
    """Desktop app metadata of a local_ session: {cliSessionId, cwd, model, ...}; None when not found."""
    lid = local_id if local_id.startswith("local_") else f"local_{local_id}"
    if not re.fullmatch(r"local_[0-9a-fA-F-]{36}", lid):
        raise Refused(f"--session {local_id!r} is not a local_<uuid> id")
    try:
        hits = list(SESSIONS_DIR.glob(f"*/*/{lid}.json"))
    except OSError:
        hits = []
    for h in hits:
        try:
            return json.loads(h.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return None


def _transcripts(cli_id: str) -> list[Path]:
    """The child's own transcript plus its subagent transcripts (memory: cost scripts count subagent files)."""
    out: list[Path] = []
    for proj in PROJECTS_DIR.glob("*"):
        main = proj / f"{cli_id}.jsonl"
        if main.is_file():
            out.append(main)
            sub = proj / cli_id / "subagents"
            if sub.is_dir():
                out.extend(sorted(sub.glob("*.jsonl")))
    return out


def _write_cost(u: dict) -> float:
    """Weighted cache-write tokens: 1h tier 2.0, 5m tier 1.25, remainder or no split 1.25 (as f1s_waste.cache_write_cost)."""
    flat = int(u.get("cache_creation_input_tokens") or 0)
    tiers = u.get("cache_creation")
    if not isinstance(tiers, dict):
        return 1.25 * flat
    t5, t1 = int(tiers.get("ephemeral_5m_input_tokens") or 0), int(tiers.get("ephemeral_1h_input_tokens") or 0)
    return 1.25 * t5 + 2.0 * t1 + 1.25 * max(flat - t5 - t1, 0)


def _weight(u: dict) -> float:
    """Weighted tokens of one usage block, the same weights as f1s_waste.weight (input 1, cache write 1.25 (5m) / 2.0 (1h),
    cache read 0.1, output 5), so child spend compares with the TOKEN WATCH numbers."""
    return (int(u.get("input_tokens") or 0) + _write_cost(u)
            + 0.1 * int(u.get("cache_read_input_tokens") or 0) + 5 * int(u.get("output_tokens") or 0))


MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")


def child_usage(paths: list[Path]) -> dict:
    """calls / peak context / Opus-relative spend / model / edited files, deduped by message.id."""
    seen, calls, peak, spend, models, edited = set(), 0, 0, 0.0, {}, set()
    for p in paths:
        try:
            fh = open(p, encoding="utf-8", errors="ignore")
        except OSError:
            continue
        with fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                m = d.get("message") if isinstance(d, dict) else None
                if not isinstance(m, dict):
                    continue
                for blk in m.get("content") or []:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use" and blk.get("name") in EDIT_TOOLS:
                        fp_ = (blk.get("input") or {}).get("file_path") or (blk.get("input") or {}).get("notebook_path")
                        if isinstance(fp_, str):
                            edited.add(_norm(fp_))
                u, mid = m.get("usage"), m.get("id")
                if not isinstance(u, dict) or not mid or mid in seen:
                    continue
                seen.add(mid)
                calls += 1
                ctx = (int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                       + int(u.get("cache_read_input_tokens") or 0))
                peak = max(peak, ctx)
                model = str(m.get("model") or "")
                fam = next((k for k in MODEL_FAMILIES if k in model), "other")
                models[fam] = models.get(fam, 0) + 1
                spend += _weight(u)
    model = max(models, key=models.get) if models else None
    return {"calls": calls, "peak_ctx": peak, "spend": round(spend), "model": model, "edited": sorted(edited),
            "transcripts": len(paths)}


def parse_facts(items) -> dict[str, str]:
    facts: dict[str, str] = {}
    for it in items or []:
        if not isinstance(it, str) or "=" not in it:
            raise Refused(f"--fact {it!r} must be key=value")
        k, v = it.split("=", 1)
        k, v = k.strip(), v.strip()
        if not NAME_RE.fullmatch(k):
            raise Refused(f"--fact key {k!r} must match {NAME_RE.pattern}")
        if k in facts and facts[k] != v:
            raise Refused(f"--fact {k} given twice with different values ({facts[k]!r} vs {v!r})")
        facts[k] = v
    return facts


def ownership_violations(plan: dict, unit: dict, touched: list[str]) -> list[dict]:
    """Touched files that sit inside another unit's `files` and outside this unit's own."""
    base = plan.get("base")
    own = _owned(unit, base)
    out = []
    for f in touched:
        if any(_match(f, pat) for pat in own):
            continue
        for other in plan["units"]:
            if other["id"] == unit["id"]:
                continue
            if any(_match(f, pat) for pat in _owned(other, base)):
                out.append({"file": f, "owned_by": other["id"]})
                break
    return out


def _touched_by(plan: dict, unit: dict, usage: dict | None) -> list[str]:
    """Attribution: the child's own Edit/Write calls when its transcript is known; otherwise only files of
    already-accepted sibling units that changed after their close (frozen files nobody may touch)."""
    touched = set(usage["edited"]) if usage else set()
    snap = plan.get("snapshot") or {}
    frozen = [o for o in plan["units"] if o["id"] != unit["id"] and o.get("status") == "accepted" and o.get("files")]
    if snap and frozen:
        touched |= set(_changed_since(snap, frozen, plan.get("base")))
    return sorted(touched)


def close_unit(seat: str, plan_id: str, unit_id: str, evidence: str, *, session: str | None = None,
               facts: list[str] | None = None, verifier: str | None = None,
               verified_sha: str | None = None, author: str | None = None) -> dict:
    c = contract()
    doc, plan = get_plan(seat, plan_id)
    unit = next((u for u in plan["units"] if u["id"] == unit_id), None)
    if unit is None:
        raise Refused(f"no unit {unit_id!r} in plan {plan_id}")
    if unit.get("status") == "accepted":
        raise Refused(f"unit {unit_id!r} is already accepted (lane {unit.get('lane_used')})")
    fact_map = parse_facts(facts)
    if unit_id == RESERVED_MERGE_ID:
        work = [u for u in plan["units"] if u["id"] != RESERVED_MERGE_ID]
        blockers = [x["key"] for x in contradictions(work + [{"id": "merge", "facts": fact_map}])]
        bad = work_violations(plan)
        if blockers or bad:
            raise Refused(f"merge refused: contradicting facts {blockers} / ownership violations {bad[:3]}; "
                          f"run `merge` to see both sides, fix or reject a unit first")
    lane = unit.get("lane") if unit.get("lane") in CLAUDE_LANES else "main"
    usage, child = None, None
    if session:
        meta = _session_meta(session)
        if meta is None or not meta.get("cliSessionId"):
            raise Refused(f"session {session} not found under {SESSIONS_DIR}")
        usage = child_usage(_transcripts(str(meta["cliSessionId"])))
        child = {"session": session if session.startswith("local_") else f"local_{session}",
                 "cli_session": meta.get("cliSessionId"), "cwd": meta.get("cwd"),
                 **{k: usage[k] for k in ("calls", "peak_ctx", "spend", "model", "transcripts")},
                 "edited": len(usage["edited"])}
    p = Path(evidence)
    ok = p.is_file() and p.stat().st_size > 0
    violations = ownership_violations(plan, unit, _touched_by(plan, unit, usage)) if ok else []
    verified = bool(ok) and not violations
    accepted = bool(c.accepted(lane, unit["difficulty"], True, verified))
    ex = executor_for({**unit, "lane": lane}) or {}
    row = {"ts": _iso(), "t": _now(), "seat": seat, "task_class": plan["task_class"], "plan": plan_id, "unit": unit_id,
           "difficulty": unit["difficulty"], "lane": lane, "provider": "main-conversation",
           "params": {"max_tokens": None, "jsonmode": False}, "latency_ms": None, "verified": verified,
           "accepted": accepted, "escalated_to": None if accepted else c.escalate(lane, unit["difficulty"], True, verified),
           "evidence": str(p), "kind": unit.get("kind"), "executor": ex.get("executor")}
    if child:
        row["child"] = {k: child[k] for k in ("session", "calls", "peak_ctx", "spend", "model")}
    if violations:
        row["note"] = f"ownership violation: {violations[:3]}"
    append_ledger(row)
    unit["attempts"] = int(unit.get("attempts") or 0) + 1
    if not ok:
        unit.update(verified=False, accepted=False, verify_note=f"evidence missing or empty: {p}")
        save_plan(seat, plan)
        raise Refused(f"evidence {p} is missing or empty; unit {unit_id!r} stays {unit.get('status')}")
    if violations:
        unit.update(verified=False, accepted=False, violations=violations,
                    verify_note=f"ownership violation: {len(violations)} file(s) owned by other units")
        save_plan(seat, plan)
        raise Refused(f"unit {unit_id!r} touched files owned by other units: "
                      + "; ".join(f"{v['file']} (owned by {v['owned_by']})" for v in violations[:5]))
    head = ""
    try:
        head = p.read_text(encoding="utf-8", errors="replace")[:400]
    except OSError:
        head = ""
    unit.update(lane_used=lane, status="accepted" if accepted else unit.get("status"), verified=True, accepted=accepted,
                brief=None, evidence={"path": str(p.resolve()), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()},
                result=head, verify_note="evidence file bound", facts=fact_map, child=child,
                author=author or (child or {}).get("session"), verifier=verifier, verified_sha=verified_sha,
                shape=unit.get("verifier") if isinstance(unit.get("verifier"), dict) else unit.get("shape"))
    # this unit's own files are now its accepted state: re-baseline them so a later sibling touching them shows
    if plan.get("snapshot") is not None and unit.get("files"):
        plan["snapshot"].update(_snapshot([unit], plan.get("base")))
    save_plan(seat, plan)
    return {"plan": plan_id, "unit": unit_id, "lane": lane, "accepted": accepted, "evidence": unit["evidence"],
            "facts": fact_map, "child": child}


def reject_unit(seat: str, plan_id: str, unit_id: str, reason: str) -> dict:
    """The main conversation overrules a verifier pass on judgment: the unit goes back to rejected and one
    ledger row (rejected=true, accepted=false) cancels its accepted row in the allocator / report stats."""
    reason = (reason or "").strip()
    if not reason:
        raise Refused("--reject needs a non-empty --reason")
    _doc, plan = get_plan(seat, plan_id)
    unit = next((u for u in plan["units"] if u["id"] == unit_id), None)
    if unit is None:
        raise Refused(f"no unit {unit_id!r} in plan {plan_id}")
    if unit.get("status") != "accepted":
        raise Refused(f"unit {unit_id!r} is {unit.get('status')!r}, not accepted; only an accepted unit can be rejected")
    lane = unit.get("lane_used") or unit.get("lane")
    row = {"ts": _iso(), "t": _now(), "seat": seat, "task_class": plan["task_class"], "plan": plan_id, "unit": unit_id,
           "difficulty": unit["difficulty"], "lane": lane, "provider": "main-conversation-reject",
           "params": {"max_tokens": None, "jsonmode": False}, "latency_ms": None, "verified": bool(unit.get("verified")),
           "accepted": False, "rejected": True, "escalated_to": None, "note": reason[:200]}
    append_ledger(row)
    unit.update(status="rejected", accepted=False, verify_note=f"rejected by main conversation: {reason[:200]}")
    save_plan(seat, plan)
    return {"plan": plan_id, "unit": unit_id, "lane": lane, "status": "rejected", "reason": reason[:200]}


def work_violations(plan: dict) -> list[dict]:
    """Files of accepted units that changed after that unit closed (each close re-baselines its own files), plus
    the violations recorded on refused closes."""
    work = [u for u in plan["units"] if u["id"] != RESERVED_MERGE_ID]
    out = []
    snap = plan.get("snapshot") or {}
    closed = [u for u in work if u.get("accepted") and u.get("files")]
    if snap and closed:
        base = plan.get("base")
        for f in _changed_since(snap, closed, base):
            owner = next((u["id"] for u in closed if any(_match(f, pat) for pat in _owned(u, base))), None)
            out.append({"file": f, "changed_after_close_of": owner})
    for u in work:
        out += [{"unit": u["id"], **v} for v in u.get("violations") or []]
    return out


def contradictions(units: list[dict]) -> list[dict]:
    """Same fact key, different values across units -> one row per key with every (unit, value)."""
    seen: dict[str, dict[str, list[str]]] = {}
    for u in units:
        for k, v in (u.get("facts") or {}).items():
            seen.setdefault(k, {}).setdefault(v, []).append(u["id"])
    return [{"key": k, "values": [{"value": v, "units": us} for v, us in sorted(vals.items())]}
            for k, vals in sorted(seen.items()) if len(vals) > 1]


_PLACEHOLDER_RE = re.compile(r"(?:n/?a|none|null|nil|todo|tbd|placeholder|lorem ipsum.*|\.{2,}|-+|\?+|\[?(?:no|empty) (?:output|content|result)s?\]?)",
                             re.IGNORECASE)
_REFUSAL_RE = re.compile(r"(?:i(?:'m| am)? (?:sorry|unable)|sorry\b|i (?:can(?:no|')t|won't|am not able)|as an ai\b|i'm not able)",
                         re.IGNORECASE)


def _norm_val(v) -> str:
    return " ".join(str(v).split()).casefold()


def reduce_lanes(work: list[dict]) -> dict:
    """Zero-model reducer between worker output and the main conversation: every accepted unit's output is
    read once; unusable output is dropped with a reason per lane id (never silently), facts that differ after
    normalisation (trim, collapse spaces, casefold) between kept units are listed as contradictions, and one
    count line says what went in and what is passed on."""
    dropped, kept, pending = [], [], 0
    for u in work:
        if not u.get("accepted"):
            pending += 1
            continue
        lane = u.get("lane_used") or u.get("lane")
        ev = (u.get("evidence") or {}).get("path") if isinstance(u.get("evidence"), dict) else None
        reason = detail = None
        text = ""
        if ev and Path(ev).is_dir():
            kept.append(u)  # a folder of results is evidence too: there is no single text to judge
            continue
        if ev:
            try:
                with open(ev, encoding="utf-8-sig", errors="replace") as fh:
                    text = fh.read(200_000)  # the checks below need the head only
            except OSError as exc:
                reason, detail = "evidence_unreadable", f"{ev}: {type(exc).__name__}"
        else:
            text = u.get("result") if isinstance(u.get("result"), str) else ""
        if reason is None:
            body = text.strip()
            shape = u.get("verifier") if isinstance(u.get("verifier"), dict) else u.get("shape")
            if not body:
                reason, detail = "empty", "no output"
            elif len(body) <= 200 and (_PLACEHOLDER_RE.fullmatch(body) or _REFUSAL_RE.match(body)):
                reason, detail = "refusal_or_placeholder", body[:60]
            elif isinstance(shape, dict) and shape.get("kind") in ("json_schema", "regex", "contains"):
                ok, note = verify_output(shape, text, u.get("prompt") or "")
                if not ok:
                    reason, detail = "wrong_shape", f"{shape['kind']}: {note}"[:160]
        if reason:
            dropped.append({"unit": u["id"], "lane": lane, "reason": reason, "detail": detail})
        else:
            kept.append(u)
    seen: dict[str, dict[str, dict]] = {}
    for u in kept:
        for k, v in (u.get("facts") or {}).items():
            seen.setdefault(k, {}).setdefault(_norm_val(v), {"value": v, "units": []})["units"].append(u["id"])
    contra = [{"key": k, "values": sorted(vals.values(), key=lambda x: x["value"])}
              for k, vals in sorted(seen.items()) if len(vals) > 1]
    by_reason: dict[str, int] = {}
    for d in dropped:
        by_reason[d["reason"]] = by_reason.get(d["reason"], 0) + 1
    line = (f"reduce: in={len(work)} pending={pending} dropped={len(dropped)}"
            + (" (" + ", ".join(f"{k}={n}" for k, n in sorted(by_reason.items())) + ")" if by_reason else "")
            + f" contradictions={len(contra)} passed={len(kept)}")
    return {"in": len(work), "pending": pending, "dropped": dropped, "dropped_by_reason": by_reason,
            "contradictions": contra, "passed": [u["id"] for u in kept], "line": line}


def _head_sha(cwd: str | None) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd or None, capture_output=True, text=True, timeout=20,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _verifier_problems(work: list[dict], base: str | None) -> list[str]:
    """A verifier must not be the unit's author, and the sha it verified must still be the current commit."""
    bad = []
    for u in work:
        v = (u.get("verifier") or "").strip()
        a = (u.get("author") or "").strip()
        if v and a and v.replace("local_", "") == a.replace("local_", ""):
            bad.append(f"{u['id']}: verifier {v} is the author")
        vs = (u.get("verified_sha") or "").strip()
        if vs:
            cur = _head_sha(u.get("cwd") or base)
            if cur != vs:
                bad.append(f"{u['id']}: verified sha {vs[:12]} != current {cur[:12] or 'UNKNOWN'}")
    return bad


def _run_verify(cmd: str, cwd: str | None) -> tuple[bool, str]:
    try:
        proc = subprocess.run(cmd, shell=True, cwd=cwd or None, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=VERIFY_TIMEOUT_S * 5, creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
    except subprocess.TimeoutExpired:
        return False, "verify timed out"
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-400:]
    return proc.returncode == 0, f"exit {proc.returncode}: {tail}"


def merge_view(seat: str, plan_id: str, verify: str | None = None) -> dict:
    """Merge verdict over the work units: every non-merge unit accepted (verifier pass or bound evidence) + no
    ownership violation + no fact contradiction + optional --verify exit 0.  MERGED means the pieces fit; the
    reserved merge unit is still the main conversation's consolidated result, closed with `close --unit merge
    --evidence`, and contract.merge_complete stays the verdict over every unit including it."""
    c = contract()
    _doc, plan = get_plan(seat, plan_id)
    work = [u for u in plan["units"] if u["id"] != RESERVED_MERGE_ID]
    reasons = []
    open_units = [u["id"] for u in work if not u.get("accepted")]
    if open_units:
        reasons.append(f"not accepted: {open_units}")
    violations = work_violations(plan)
    if violations:
        reasons.append(f"ownership violations: {violations[:5]}")
    contra = contradictions(work)
    if contra:
        reasons.append("contradictions: " + "; ".join(
            f"{x['key']}: " + " vs ".join(f"{y['value']!r} ({','.join(y['units'])})" for y in x["values"]) for x in contra))
    red = reduce_lanes(work)
    if red["dropped"]:
        reasons.append("reducer dropped: " + "; ".join(f"{d['unit']} ({d['reason']}: {d['detail']})" for d in red["dropped"]))
    verify_note = None
    if verify:
        reasons += [f"verifier rejected: {x}" for x in _verifier_problems(work, plan.get("base"))]
    if verify and not reasons:
        ok, verify_note = _run_verify(verify, plan.get("base"))
        if not ok:
            reasons.append(f"--verify failed: {verify_note}")
    verdict = "MERGED" if not reasons else "NOT MERGED"
    flags = [bool(u.get("accepted")) for u in plan["units"]]
    attempt_lanes = [r["lane"] for r in ledger_rows(seat) if r.get("plan") == plan_id and r.get("lane") in c.LANES]
    children = [u["child"] for u in work if u.get("child")]
    view = {"plan": plan_id, "seat": seat, "goal": plan["goal"], "verdict": verdict, "reasons": reasons,
            "units": [{"id": u["id"], "title": u["title"], "lane_used": u.get("lane_used"), "lane": u.get("lane"),
                       "kind": u.get("kind"), "status": u.get("status"), "accepted": bool(u.get("accepted")),
                       "facts": u.get("facts") or {}, "evidence": (u.get("evidence") or {}).get("path"),
                       "result_head": (u.get("result") or "")[:160]} for u in plan["units"]],
            "contradictions": contra, "ownership_violations": violations, "verify": verify_note,
            "reduce": red, "reduce_line": red["line"],
            "merge_complete": bool(c.merge_complete(flags)),
            "claude_tokens": int(c.claude_tokens(attempt_lanes)), "attempt_lanes": attempt_lanes,
            "child_spend": sum(int(ch.get("spend") or 0) for ch in children), "children": len(children),
            "awaiting_claude": [u["id"] for u in plan["units"] if u.get("status") == "awaiting_claude"],
            "next": (f"write the consolidated result, then close --unit {RESERVED_MERGE_ID} --evidence <PATH>"
                     if verdict == "MERGED" and not all(flags) else None),
            "pfkt": "skipped: pfkt_work_graph.close-node binds per-unit evidence files newer than its graph; plan results "
                    "live in the store, so the PFKT graph is closed by the main conversation, not by this engine"}
    return view


# --------------------------------------------------------------------------- allocate / report
def allocate(seat: str, task_class: str, difficulty: str, has_verifier: bool, kind: str | None = None) -> dict:
    c = contract()
    if difficulty not in c.DIFFICULTIES:
        raise Refused(f"unknown difficulty {difficulty!r} (contract: {list(c.DIFFICULTIES)})")
    stats = stats_from_ledger(seat, task_class, difficulty)
    lane = c.choose(difficulty, has_verifier, stats)
    total = sum(n for n, _a in stats.values())
    return {"seat": seat, "task_class": task_class, "difficulty": difficulty, "has_verifier": has_verifier, "lane": lane,
            "stats": {k: {"attempts": n, "accepted": a} for k, (n, a) in sorted(stats.items())},
            "mode": "exploration (no ledger rows for this seat/task_class/difficulty)" if total == 0 else "ledger",
            "children": child_rows(seat, None, kind) if lane == "claude_sub" or kind else [],
            "child_executor": executor_for({"lane": "claude_sub", "kind": kind, "difficulty": difficulty}) if lane == "claude_sub" else None,
            "ledger": str(ledger_path())}


def report(seat: str | None = None, days: int = 7) -> dict:
    since = _now() - days * 86400 if days and days > 0 else None
    groups: dict[tuple, dict] = {}
    for row in ledger_rows(seat, since):
        key = (row.get("seat"), row.get("task_class"), row.get("difficulty"), row.get("lane"))
        g = groups.setdefault(key, {"attempts": 0, "accepted": 0, "latencies": [], "claude_tokens_avoided": 0})
        if row.get("rejected") is True:       # close --reject cancels an earlier accepted row
            g["accepted"] = max(0, g["accepted"] - 1)
            if row.get("lane") in ENGINE_LANES:
                g["claude_tokens_avoided"] = max(0, g["claude_tokens_avoided"] - 1)
            continue
        g["attempts"] += 1
        acc = row.get("accepted") is True
        g["accepted"] += 1 if acc else 0
        if isinstance(row.get("latency_ms"), (int, float)):
            g["latencies"].append(float(row["latency_ms"]))
        if acc and row.get("lane") in ENGINE_LANES:
            g["claude_tokens_avoided"] += 1
    out = []
    for (s, tc, d, lane), g in sorted(groups.items(), key=lambda kv: tuple(str(x) for x in kv[0])):
        out.append({"seat": s, "task_class": tc, "difficulty": d, "lane": lane, "attempts": g["attempts"],
                    "accepted": g["accepted"], "acceptance_rate": round(g["accepted"] / g["attempts"], 3) if g["attempts"] else 0.0,
                    "median_latency_ms": statistics.median(g["latencies"]) if g["latencies"] else None,
                    "claude_tokens_avoided": g["claude_tokens_avoided"]})
    return {"days": days, "seat": seat, "rows": out, "children": child_rows(seat, since), "ledger": str(ledger_path())}


def child_rows(seat: str | None = None, since: float | None = None, kind: str | None = None) -> list[dict]:
    """claude_sub closes grouped by (kind, executor, model): does a child pay?  spend = weighted tokens of the
    child's own transcript (f1s_waste weights), so it compares with what the main conversation would spend."""
    groups: dict[tuple, dict] = {}
    for row in ledger_rows(seat, since):
        if row.get("lane") != "claude_sub" or row.get("rejected") is True:
            continue
        if kind and row.get("kind") != kind:
            continue
        ch = row.get("child") or {}
        key = (row.get("kind"), row.get("executor"), ch.get("model"))
        g = groups.setdefault(key, {"closes": 0, "accepted": 0, "measured": 0, "spend": 0, "peak": []})
        g["closes"] += 1
        g["accepted"] += 1 if row.get("accepted") is True else 0
        if ch:
            g["measured"] += 1
            g["spend"] += int(ch.get("spend") or 0)
            g["peak"].append(int(ch.get("peak_ctx") or 0))
    out = []
    for (k, ex, model), g in sorted(groups.items(), key=lambda kv: tuple(str(x) for x in kv[0])):
        out.append({"kind": k, "executor": ex, "model": model, "closes": g["closes"], "accepted": g["accepted"],
                    "acceptance_rate": round(g["accepted"] / g["closes"], 3) if g["closes"] else 0.0,
                    "measured": g["measured"], "spend_total": g["spend"],
                    "spend_per_accepted": round(g["spend"] / g["accepted"]) if g["accepted"] and g["measured"] else None,
                    "median_peak_ctx": statistics.median(g["peak"]) if g["peak"] else None})
    return out


# --------------------------------------------------------------------------- CLI
def _print(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


def _read_json_file(path: str):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read JSON {path}: {type(exc).__name__}")


def cmd_plan(a) -> int:
    seat = _check_name("seat", a.seat)
    task_class = _check_name("task-class", a.task_class or "general")
    goal = (a.goal or "").strip()
    if not goal:
        raise Refused("--goal must not be empty")
    if a.units:
        units = validate_units(_read_json_file(a.units))
    elif a.auto:
        if not a.task_file:
            raise Refused("--auto needs --task-file")
        try:
            task_text = Path(a.task_file).read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise Refused(f"cannot read --task-file: {type(exc).__name__}")
        units = propose_units(goal + "\n\n" + task_text)
    else:
        raise Refused("plan needs --units UNITS.json or --auto --task-file T")
    plan = build_plan(seat, goal, task_class, units, base=a.base)
    path = save_plan(seat, plan)
    view = plan_view(plan)
    view["store"] = str(path)
    _print(view)
    return 0


def cmd_run(a) -> int:
    _print(run_plan(_check_name("seat", a.seat), a.plan, workers=a.workers, claude_mode=a.claude))
    return 0


def cmd_close(a) -> int:
    if a.reject:
        _print(reject_unit(_check_name("seat", a.seat), a.plan, a.unit, a.reason or ""))
        return 0
    if not a.evidence:
        raise Refused("close needs --evidence FILE (or --reject --reason TEXT)")
    _print(close_unit(_check_name("seat", a.seat), a.plan, a.unit, a.evidence, session=a.session, facts=a.fact,
                       verifier=a.verifier, verified_sha=a.verified_sha, author=a.author))
    return 0


def cmd_merge(a) -> int:
    view = merge_view(_check_name("seat", a.seat), a.plan, verify=a.verify)
    _print(view)
    if a.strict and (view["verdict"] != "MERGED" or view["reduce"]["contradictions"]):
        return 1
    return 0


def cmd_allocate(a) -> int:
    _print(allocate(_check_name("seat", a.seat), _check_name("task-class", a.task_class), a.difficulty,
                    (a.verifier or "yes") == "yes", kind=a.kind))
    return 0


def cmd_report(a) -> int:
    _print(report(_check_name("seat", a.seat) if a.seat else None, a.days))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="f1s_parallel.py", description="F1S parallel-work engine (free-pool units, contract-decided lanes)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="split a goal into units and choose a lane per unit")
    p.add_argument("--seat", required=True)
    p.add_argument("--goal", required=True)
    p.add_argument("--task-class", default="general")
    p.add_argument("--units", help="UNITS.json: [{id,title,difficulty,verifier|null,prompt,deps,files?,kind?,cwd?}]")
    p.add_argument("--base", help="directory relative `files` resolve against (default: current directory)")
    p.add_argument("--auto", action="store_true", help="ask the free pool to propose the units from --task-file")
    p.add_argument("--task-file")
    p.set_defaults(fn=cmd_plan)
    r = sub.add_parser("run", help="dispatch ready free/local units in parallel; brief claude_sub/main units")
    r.add_argument("--seat", required=True)
    r.add_argument("--plan", required=True)
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--claude", choices=["headless", "brief"], default="brief")
    r.set_defaults(fn=cmd_run)
    c = sub.add_parser("close", help="the main conversation closes a claude_sub/main unit with a verified artifact")
    c.add_argument("--seat", required=True)
    c.add_argument("--plan", required=True)
    c.add_argument("--unit", required=True)
    c.add_argument("--evidence")
    c.add_argument("--reject", action="store_true", help="overrule an accepted unit that passed its verifier but is wrong")
    c.add_argument("--reason", help="why the unit is rejected (required with --reject; written to the ledger row)")
    c.add_argument("--session", help="local_<uuid> of the child conversation: its transcript tokens + edited files are recorded")
    c.add_argument("--fact", action="append", help="key=value fact the unit established (merge fails on contradictions)")
    c.add_argument("--verifier", help="session/agent id that verified the unit (merge --verify refuses it if it is the author)")
    c.add_argument("--author", help="author session/agent id when --session is not given")
    c.add_argument("--verified-sha", help="commit sha the verifier checked (merge --verify refuses it if HEAD moved)")
    c.set_defaults(fn=cmd_close)
    m = sub.add_parser("merge", help="consolidated view + contract.merge_complete verdict + Claude tokens")
    m.add_argument("--seat", required=True)
    m.add_argument("--plan", required=True)
    m.add_argument("--verify", help="shell command that must exit 0 (run in the plan base) before MERGED")
    m.add_argument("--strict", action="store_true", help="exit 1 unless the verdict is MERGED")
    m.set_defaults(fn=cmd_merge)
    al = sub.add_parser("allocate", help="which lane the contract chooses from the ledger stats")
    al.add_argument("--seat", required=True)
    al.add_argument("--task-class", required=True)
    al.add_argument("--difficulty", required=True)
    al.add_argument("--verifier", choices=["yes", "no"], default="yes")
    al.add_argument("--kind", choices=list(KINDS), help="show child-conversation stats for this unit kind")
    al.set_defaults(fn=cmd_allocate)
    rp = sub.add_parser("report", help="per (seat, task_class, difficulty, lane) acceptance, latency, tokens avoided")
    rp.add_argument("--seat")
    rp.add_argument("--days", type=int, default=7)
    rp.set_defaults(fn=cmd_report)
    return ap


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:          # argparse usage error -> 2, --help -> 0
        return 2 if exc.code not in (0, None) else 0
    try:
        return int(args.fn(args) or 0)
    except Refused as exc:
        sys.stdout.write(f"refused: {exc}\n")
        return 1
    except Exception as exc:  # noqa: BLE001 - never raise to the console
        sys.stdout.write(f"refused: {type(exc).__name__}: {str(exc)[:300]}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
