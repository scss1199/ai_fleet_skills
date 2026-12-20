#!/usr/bin/env python3
"""f1s_reuse.py -- keep what is reused, retire what was made once: every cwd judged by numbers no model writes.

operator 2026-11-11: build the all-cwd scan into F1S -- leave no file that was only ever produced, and keep
strengthening what is meaningful and reused.  The hand audit this engine repeats (2026-11-10) found 59 GB of per-run
copies nobody read and 8 engines nothing called, next to 216 engines in steady cross-cwd use.

  USE      every Bash / PowerShell command in every cwd's transcripts of the last DAYS days: which .py ran, in how
           many chats, from how many cwds (cached per transcript: an unchanged transcript is never re-read).
  CODE     per script (hub engines; each live cwd's own .py): transcript use + files naming it (code, registry JSON,
           hooks, riders, skills) + a test + commits in 60 days ->
             KEEP  run from 2+ cwds or 3+ chats, or named by 2+ code files and tested / recently changed
             JUNK  older than GRACE_D days, no chat ran it, nothing names it, no test, at most one commit in 60 days
             WEAK  at most one chat, at most one naming file, no test          MID  everything else
  STORES   per directory under the state roots (_registry, _logs, <cwd>/evidence, <cwd>/runtime, <cwd>/_registry):
           files, bytes, newest file, share older than STALE_D, whether any code / memory note / charter names it ->
             NO_READER  nothing names it and nothing was written for STALE_D days
             HEAVY      HEAVY_FILES files or HEAVY_BYTES bytes (a per-run copy store until its writer shows a TTL)
             NO_TTL     named by code, 500+ files, half of them older than STALE_D days
  APPLY    (tick --apply) JUNK hub engines and NO_READER stores git does not track move to
           _delete/<date>-f1s-reuse/<same relative path>: a rename, undone by moving back.  Never a tracked store,
           never a media store, never <cwd>/runtime or <cwd>/_registry (listed for the seat instead), never the
           protected trees.  Permanent deletion stays the operator's.
  STRENGTHEN the KEEP set ranked by cross-cwd use: the most-used scripts without a test (write that test first) and
           cwd-local scripts other cwds already run (promote to the hub).
  LEDGER   _registry/f1s-reuse.json (one file, overwritten; HISTORY daily count rows inside it).  The curator sees one
           line per turn (curator_orders.injection); f1s_control.tick starts one detached tick a day.

    python f1s_reuse.py scan [--cwd PATH ...]     measure only, print the table
    python f1s_reuse.py tick [--apply]            every live cwd + the hub; --apply moves the safe set
    python f1s_reuse.py status                    last ledger summary
    python f1s_reuse.py born [--cwd PATH ...]     per-run file families of the last ledger and the code that writes each
  BORN     files created in the last BORN_D days that git does not track, grouped by name with the digits removed: a
           family of FAMILY_MIN+ that one code file names and never removes is PER_RUN (the writer is the thing to
           change: overwrite one file or write nothing); one no code names is NO_WRITER (a conversation's scratch).
           Nothing is moved for these: the seat gets the writer's name, so the files stop being made.
           STOPPED: the family was made on STOPPED_DAYS+ different days and nothing was born for QUIET_H hours and for
           QUIET_GAPS times its longest earlier pause (a weekly writer is not stopped after a quiet day): the writer
           was fixed and only its stock is left.  tick --apply moves hub-state and <cwd>/evidence stock to
           _delete once; a stopped family in a seat's runtime is listed for the seat.
    python f1s_reuse.py stock CWD FAMILY [--apply] [--bucket NAME]
                                                  the curator just fixed a writer: move that family's untracked stock
                                                  to _delete now instead of waiting for the STOPPED verdict (FAMILY
                                                  takes * and ?, as printed by `rate`)
    python f1s_reuse.py retire STORE ... [--bucket NAME]   move stores the last scan lists as NO_READER, git-tracked or not
    python f1s_reuse.py rate [--hours N]          files born in the last N hours under the hub state roots, by family,
                                                  with the per-day rate: a writer fix is judged the same hour
    python f1s_reuse.py dup [--min-mb N] [--cwd PATH ...]   the same bytes kept in two places (size + head/tail hash)
  DUP      data files of DUP_MIN+ bytes whose size and head/tail hash match another file: one owner path is enough.
           Listed with the wasted bytes; nothing is moved (which copy is the owner is the reader's decision).
Kill switch: _registry/run-until-done.json  "reuse": {"enabled": false}.  Nothing here calls a model.
"""
from __future__ import annotations

import argparse
import collections
import fnmatch
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import COMMON as HUB, REGISTRY  # noqa: E402

LEDGER = os.path.join(REGISTRY, "f1s-reuse.json")
LOCK = os.path.join(REGISTRY, "f1s-reuse.lock")
CONFIG = os.path.join(REGISTRY, "run-until-done.json")
PROJECTS = os.path.join(os.path.expanduser("~"), ".claude", "projects")
ENGINES = os.path.dirname(os.path.abspath(__file__))
DAYS = 30
STALE_D = 30
GRACE_D = 14
HEAVY_FILES = 20000
HEAVY_BYTES = 1_000_000_000
WALK_CAP = 60000
MAX_MOVES = 25
HISTORY = 60
NW = 0x08000000 if os.name == "nt" else 0
PY = re.compile(r"([A-Za-z0-9_-]+[.]py)(?![A-Za-z0-9_])")
TOK = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
SKIP_SCRIPT = re.compile(r"^(__init__|__main__|conftest|setup|test_.*|.*_test)[.]py$")
PROTECTED = re.compile(r"(^|/)(quant|fracdigi|ai_accountancy|_secrets|_delete|env|[.]git|node_modules|[.]venv|venv|toolchains|hubmath)(/|$)", re.I)
MEDIA = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov", ".mkv", ".wav", ".mp3", ".m4a", ".flac", ".pdf", ".psd", ".xlsx")
HUB_STATE = ("_registry", "_logs")
SEAT_STATE = ("evidence", "runtime", "_registry")
AUTO_SEAT_STATE = ("evidence",)          # the only cwd-local root the curator moves; the rest is listed for the seat
BORN_D = 30
FAMILY_MIN = 3
QUIET_H = 24            # no birth for this long, and for QUIET_GAPS times the longest pause the family ever had ...
QUIET_GAPS = 3
STOPPED_DAYS = 3        # ... in a family that was made on this many different days = the writer stopped, stock is left
FAMILY_FILES = 6000     # paths kept per family for the stock move
DUP_MIN = 1_000_000
DUP_CHUNK = 262_144
DUP_SKIP = {".git", "node_modules", "venv", ".venv", "site-packages", "__pycache__", "worktrees", "_delete", "toolchains"}
VAR = re.compile(r"[0-9a-f]{8,}|\d+")
CODE_EXT = (".py", ".ps1", ".cmd", ".bat", ".sh", ".vbs", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".cs", ".lean", ".css", ".html")
BORN_SKIP = {"__pycache__", "node_modules", "venv", "site-packages", "worktrees", "dist", "build", "models", "public", "toolchains"}
CACHE_DIR = re.compile(r"cache|^Profile \d+$|^User Data$|-junction$", re.I)
GENERIC_DIR = {"logs", "runtime", "data", "raw", "evidence", "reports", "cards", "work", "output", "outputs", "state", "json"}
TTL = re.compile(r"os[.]remove|[.]unlink[(]|rmtree|os[.]replace|RotatingFileHandler|keep_last|prune[(]|_prune|retention|max_age")


def _now() -> float:
    return time.time()


def _rel(path: str) -> str:
    return os.path.relpath(path, HUB).replace(os.sep, "/")


def enabled() -> bool:
    try:
        with open(CONFIG, encoding="utf-8-sig") as fh:
            return (json.load(fh).get("reuse") or {}).get("enabled", True) is not False
    except (OSError, ValueError):
        return True


def load() -> dict:
    try:
        with open(LEDGER, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        doc = {}
    doc.setdefault("schema", "f1s-reuse/1")
    doc.setdefault("usage_cache", {})
    doc.setdefault("history", [])
    return doc


def save(doc: dict) -> None:
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False)
    os.replace(tmp, LEDGER)


# ------------------------------------------------------------------ USE
def _commands(path: str) -> dict:
    found: collections.Counter = collections.Counter()
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                if b"tool_use" not in raw or b".py" not in raw:
                    continue
                try:
                    content = (json.loads(raw).get("message") or {}).get("content")
                except ValueError:
                    continue
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in ("Bash", "PowerShell"):
                        for name in set(PY.findall(str((block.get("input") or {}).get("command", "")))):
                            found[name] += 1
    except OSError:
        pass
    return dict(found)


def seat_of(project: str, hub: str | None = None) -> str:
    """Transcript folder -> the cwd it belongs to: C--ai-workspace-ai-nuwa-scripts and a worktree of ai_nuwa are both ai_nuwa."""
    m = re.match(r"C--ai-workspace-(.+)$", project)
    if not m:
        return project
    rest, hub = m.group(1), hub or HUB
    parts = rest.split("-")
    for n in range(len(parts), 0, -1):
        for cand in ("_".join(parts[:n]), "-".join(parts[:n])):
            if os.path.isdir(os.path.join(hub, cand)):
                return cand
    return rest


def usage(days: float = DAYS, projects: str | None = None, now: float | None = None, cache: dict | None = None) -> dict:
    """script basename -> {"chats": n, "cwds": [project dirs], "calls": n} over transcripts touched within `days`."""
    projects = projects or PROJECTS
    now = now or _now()
    cut = now - days * 86400
    cache = cache if cache is not None else {}
    out: dict = {}
    seen = set()
    paths = glob.glob(os.path.join(projects, "*", "*.jsonl")) + glob.glob(os.path.join(projects, "*", "*", "subagents", "*.jsonl"))
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_mtime < cut:
            continue
        seen.add(path)
        hit = cache.get(path)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            found = hit[2]
        else:
            found = _commands(path)
            cache[path] = [st.st_mtime, st.st_size, found]
        project = seat_of(os.path.relpath(path, projects).split(os.sep)[0])
        for name, calls in found.items():
            row = out.setdefault(name, {"chats": 0, "cwds": set(), "calls": 0})
            row["chats"] += 1
            row["cwds"].add(project)
            row["calls"] += calls
    for stale in [k for k in cache if k not in seen]:
        del cache[stale]
    for row in out.values():
        row["cwds"] = sorted(row["cwds"])
    return out


# ------------------------------------------------------------------ static references
def _tokens(path: str, cap: int = 3_000_000) -> set:
    try:
        if os.path.getsize(path) > cap:
            return set()
        with open(path, encoding="utf-8", errors="replace") as fh:
            return {t.rstrip(".-") for t in TOK.findall(fh.read())}
    except OSError:
        return set()


def hub_corpus(hub: str | None = None) -> dict:
    """path -> token set for everything that can name a script or a store without a model running it."""
    hub = hub or HUB
    j = os.path.join
    pats = [j(hub, "_skill", "engines", "*.py"), j(hub, "_skill", "engines", "tests", "*.py"), j(hub, "_harness", "*.py"),
            j(hub, "_harness", "runtime", "*.py"), j(hub, "_harness", "hooks", "*.py"), j(hub, "_lean", "*.py"), j(hub, "_lean", "fames", "*.py"),
            j(hub, "_registry", "*.json"), j(hub, "_registry", "hubclock", "*.json"), j(hub, "_skill", "fleet-skills", "*", "SKILL.md"),
            j(hub, "_skill", "fleet-skills", "*", "scripts", "*.py"), j(os.path.expanduser("~"), ".claude", "settings.json"),
            j(hub, "*", ".claude", "settings*.json"), j(hub, "*", ".cursor", "hooks.json"), j(hub, "*", "AGENTS.md"), j(hub, "*", "CLAUDE.md"),
            j(hub, "*", ".claude", "skills", "*", "SKILL.md"), j(hub, "ai_darkhero", "tray", "*.py"), j(hub, "ai_darkhero", "scripts", "*.py"),
            j(hub, "ai_darkhero", "line", "*.py"), j(PROJECTS, "*", "memory", "*.md")]
    corpus = {}
    for pat in pats:
        for path in glob.glob(pat):
            base = os.path.basename(path)
            if "_delete" in path or base.startswith("f1s-reuse") or base in ("f1s_reuse.py", "test_f1s_reuse.py"):
                continue
            corpus[path] = _tokens(path)
    return corpus


def seat_corpus(cwd: str, files: list[str]) -> dict:
    corpus = {p: _tokens(p) for p in files}
    for pat in ("*.json", "*.md", "*.ps1", "*.bat", "*.cmd", "*.toml", "*.yml", "*.yaml", "*.sh"):
        for path in glob.glob(os.path.join(cwd, pat)):
            corpus[path] = _tokens(path, 400_000)
    return corpus


def _kind(path: str) -> str:
    return "doc" if path.endswith(".md") else "code"


def commits60(top: str) -> collections.Counter:
    try:
        run = subprocess.run(["git", "-C", top, "log", "--since=60 days ago", "--name-only", "--pretty=format:", "--", "."],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, creationflags=NW)
    except (OSError, subprocess.SubprocessError):
        return collections.Counter()
    return collections.Counter(os.path.basename(line.strip()) for line in run.stdout.splitlines() if line.strip())


def verdict(row: dict) -> str:
    if len(row["cwds"]) >= 2 or row["chats"] >= 3 or (row["code_refs"] >= 2 and (row["test"] or row["commits60"] >= 2)):
        return "KEEP"
    unused = row["chats"] == 0 and row["code_refs"] == 0 and row["doc_refs"] == 0 and not row["test"]
    if unused and row["commits60"] <= 1 and row.get("age_days", GRACE_D) >= GRACE_D:
        return "JUNK"
    if row["chats"] <= 1 and row["code_refs"] <= 1 and not row["test"]:
        return "WEAK"
    return "MID"


def scan_code(files: list[str], use: dict, corpus: dict, commits: collections.Counter, tests: set, now: float | None = None) -> list[dict]:
    now = now or _now()
    rows = []
    for path in files:
        base = os.path.basename(path)
        if SKIP_SCRIPT.match(base):
            continue
        stem = base[:-3]
        mod = stem.replace("-", "_")
        names = {stem, mod, base, mod + ".py"}
        refs = [q for q, toks in corpus.items() if os.path.normcase(q) != os.path.normcase(path) and not names.isdisjoint(toks)]
        u = use.get(base) or {"chats": 0, "cwds": [], "calls": 0}
        try:
            age = (now - os.path.getmtime(path)) / 86400
        except OSError:
            age = 0.0
        row = {"file": _rel(path), "chats": u["chats"], "cwds": u["cwds"], "calls": u["calls"],
               "code_refs": sum(1 for q in refs if _kind(q) == "code"), "doc_refs": sum(1 for q in refs if _kind(q) == "doc"),
               # a test under another name still tests it: git_smart.exe was listed first of "198 untested" while
               # test_git_smart_scope.py loads it (2026-11-11)
               "test": ("test_" + mod + ".py") in tests or ("test_" + stem + ".py") in tests
               or any(os.path.basename(q).startswith("test_") for q in refs), "commits60": commits.get(base, 0),
               "age_days": round(age, 1)}
        row["verdict"] = verdict(row)
        rows.append(row)
    return rows


# ------------------------------------------------------------------ STORES
def _tracked(path: str) -> bool:
    try:
        run = subprocess.run(["git", "-C", os.path.dirname(path), "ls-files", "--", os.path.basename(path)],
                             capture_output=True, text=True, timeout=60, creationflags=NW)
    except (OSError, subprocess.SubprocessError):
        return True                      # unknown counts as tracked: never move what git may hold
    return run.returncode != 0 or bool(run.stdout.strip())


def _junction(path: str) -> bool:
    try:
        return os.path.islink(path) or os.path.isjunction(path)
    except (OSError, AttributeError):
        return False


def _checkout(path: str) -> bool:
    """A directory that is itself a git checkout (.git directory, or .git file for worktrees/submodules)."""
    return os.path.exists(os.path.join(path, ".git"))


def _cache_marked(path: str) -> bool:
    """A directory that tools (cargo, pip, ...) mark as a cache with a CACHEDIR.TAG file: build output, not data."""
    return os.path.isfile(os.path.join(path, "CACHEDIR.TAG"))


def measure_store(path: str, now: float, cap: int = WALK_CAP) -> dict:
    n = size = old = media = 0
    newest = 0.0
    capped = False
    cut = now - STALE_D * 86400
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not _junction(os.path.join(root, d))]
        for name in files:
            try:
                st = os.stat(os.path.join(root, name))
            except OSError:
                continue
            n += 1
            size += st.st_size
            newest = max(newest, st.st_mtime)
            old += st.st_mtime < cut
            media += name.lower().endswith(MEDIA)
        if n >= cap:
            capped = True
            break
    return {"files": n, "bytes": size, "newest_days": round((now - newest) / 86400, 1) if newest else None,
            "old_share": round(old / n, 2) if n else 0.0, "media_share": round(media / n, 2) if n else 0.0, "capped": capped}


def store_verdict(row: dict) -> str:
    out = []
    if not row["named"] and (row["newest_days"] is None or row["newest_days"] > STALE_D):
        out.append("NO_READER")
    if row["capped"] or row["files"] >= HEAVY_FILES or row["bytes"] >= HEAVY_BYTES:
        out.append("HEAVY")
    if row["named"] and row["files"] >= 500 and row["old_share"] >= 0.5:
        out.append("NO_TTL")
    return "+".join(out) or "OK"


def scan_stores(roots: list[tuple[str, bool]], tokens: set, now: float | None = None) -> list[dict]:
    """roots: (directory, auto).  Every direct child directory of a root is one store; auto marks roots the curator may move from."""
    now = now or _now()
    rows = []
    for root, auto in roots:
        if not os.path.isdir(root) or _junction(root):
            continue
        for name in sorted(os.listdir(root)):
            path = os.path.join(root, name)
            if not os.path.isdir(path) or _junction(path) or PROTECTED.search(_rel(path)):
                continue
            row = {"store": _rel(path), "auto": auto, "named": name in tokens, **measure_store(path, now)}
            row["verdict"] = store_verdict(row)
            if row["verdict"] != "OK":
                rows.append(row)
    return rows


# ------------------------------------------------------------------ BORN: per-run file families and the code that writes them
def _family(rel: str) -> tuple[str, str]:
    """(directory pattern, name pattern): digit runs and long hex collapse to #, so one writer's per-run files are one family."""
    head, name = os.path.split(rel)
    stem, ext = os.path.splitext(name)
    return VAR.sub("#", head), VAR.sub("#", stem) + ext.lower()


def _needles(example: str) -> list[str]:
    """Literal text a writer must contain to produce this name: the stem's fixed pieces, else the nearest fixed parent directory."""
    head, name = os.path.split(example)
    fixed = [c for c in VAR.split(os.path.splitext(name)[0]) if len(c.strip("_-. ")) >= 4]
    if fixed:
        return fixed
    for part in reversed(head.split("/")):
        if part and not VAR.search(part) and part.lower() not in GENERIC_DIR and len(part) >= 4:
            return [part]
    return []


def _built_name_writers(example: str, texts: dict) -> list[str]:
    """Code that names the family's fixed parent directory and a short fixed piece of the stem."""
    head, name = os.path.split(example)
    parent = next((p for p in reversed(head.split("/")) if p and not VAR.search(p) and len(p) >= 4), "")
    pieces = [c for c in re.split(r"[^A-Za-z]+", VAR.sub(" ", os.path.splitext(name)[0])) if len(c) >= 2]
    if not parent or not pieces:
        return []
    quoted = [re.compile(r"""["'/\]%s[-_."']""" % re.escape(c)) for c in pieces[:2]]
    return sorted(p for p, text in texts.items() if parent in text and any(q.search(text) for q in quoted))


def delete_inflow(root: str | None = None, days: int = 3, now: float | None = None) -> list[dict]:
    """Files that landed in _delete/<date>-<class>/ on each of the last `days` days, by class.

    The number F1S is judged by here: a file moved to _delete was still made, still moved, and still waits for the
    operator to remove it by hand. It falls only when a writer stops making the file."""
    root = root or os.path.join(HUB, "_delete")
    now = now or _now()
    out = []
    for back in range(1, days + 1):
        day = time.strftime("%Y-%m-%d", time.localtime(now - back * 86400))
        row = {"day": day, "files": 0, "by": {}}
        for path in glob.glob(os.path.join(root, day + "-*")):
            n = sum(len(files) for _r, _d, files in os.walk(path))
            row["by"][os.path.basename(path)[len(day) + 1:]] = n
            row["files"] += n
        out.append(row)
    return out


def code_texts(files: list[str], cap: int = 1_500_000) -> dict:
    out = {}
    for path in files:
        try:
            if os.path.getsize(path) <= cap:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    out[path] = fh.read()
        except OSError:
            pass
    return out


def _birth(st: os.stat_result) -> float:
    """Creation time: st_birthtime where the platform has it (st_ctime is the metadata-change time elsewhere)."""
    return getattr(st, "st_birthtime", st.st_ctime)


def born(cwd: str, texts: dict, tracked: set, now: float | None = None, days: float = BORN_D, cap: int = WALK_CAP * 5,
         raw: bool = False, family_min: int = FAMILY_MIN) -> list[dict]:
    """Families of FAMILY_MIN+ untracked non-code files created in the last `days` under cwd, with the code that can have written them.

    PER_RUN    one code file holds the name and it never removes anything: each run leaves a file only its writer knows
    NO_WRITER  no code holds the name: a conversation wrote them by hand (scratch that belonged in the session scratchpad)
    STOPPED    a PER_RUN family made on STOPPED_DAYS+ days with no birth for QUIET_H hours: the writer no longer makes it
    Families two or more code files name are in use and not listed; neither are caches, junctions or files git tracks.
    raw=True lists every family with no writer lookup (the live rate of a store)."""
    now = now or _now()
    cut = now - days * 86400
    fam: dict = {}
    seen = 0
    for root, dirs, files in os.walk(cwd):
        rel_root = os.path.relpath(root, cwd).replace(os.sep, "/")
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in BORN_SKIP and not CACHE_DIR.search(d)
                   and not PROTECTED.search(f"{rel_root}/{d}/") and not _junction(os.path.join(root, d))
                   and not _checkout(os.path.join(root, d)) and not _cache_marked(os.path.join(root, d))]  # a cloned repo's tracked files are not a writer's per-run output
        for name in files:
            seen += 1
            ext = os.path.splitext(name)[1].lower()
            if ext in CODE_EXT or ext in (".pyc", ".lock"):
                continue
            path = os.path.join(root, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            birth = _birth(st)
            if birth < cut:
                continue
            rel = os.path.relpath(path, cwd).replace(os.sep, "/")
            row = fam.setdefault(_family(rel), {"n": 0, "bytes": 0, "tracked": 0, "example": rel, "newest": 0.0, "hours": set(), "files": []})
            row["n"] += 1
            row["bytes"] += st.st_size
            is_tracked = os.path.normcase(path) in tracked
            row["tracked"] += is_tracked
            row["newest"] = max(row["newest"], birth)
            row["hours"].add(int(birth // 3600))
            if not is_tracked and len(row["files"]) < FAMILY_FILES:
                row["files"].append(rel)
        if seen >= cap:
            break
    rows = []
    for (head, name), row in fam.items():
        if row["n"] < family_min or row["tracked"] * 2 > row["n"]:
            continue
        last_h = round(max(0.0, now - row["newest"]) / 3600, 1)
        if raw:
            rows.append({"family": f"{head}/{name}".lstrip("/"), "n": row["n"], "bytes": row["bytes"], "example": row["example"],
                         "last_h": last_h, "writer": "", "verdict": "RAW", "_files": row["files"]})
            continue
        needles = _needles(row["example"])
        writers = sorted(p for p, text in texts.items() if needles and any(n in text for n in needles))
        if len(writers) >= 2:
            continue
        ttl = bool(writers) and bool(TTL.search(texts[writers[0]]))
        if ttl:
            continue
        if not writers:  # a name built by concatenation ("agc-" + seat + ...) holds no whole needle: directory + a stem piece
            writers = _built_name_writers(row["example"], texts)
        verdict = "PER_RUN" if writers else "NO_WRITER"
        hours = sorted(row["hours"])
        pause = max((b - a for a, b in zip(hours, hours[1:])), default=0)
        if writers and last_h >= max(QUIET_H, QUIET_GAPS * pause) and len({h // 24 for h in hours}) >= STOPPED_DAYS:
            verdict = "STOPPED"
        rows.append({"family": f"{head}/{name}".lstrip("/"), "n": row["n"], "bytes": row["bytes"], "example": row["example"],
                     "last_h": last_h, "writer": _rel(writers[0]) if writers else "", "verdict": verdict,
                     "_files": row["files"] if verdict == "STOPPED" else []})
    return sorted(rows, key=lambda r: (-r["n"], -r["bytes"]))


def rate(hours: float = 6, roots: list[str] | None = None, now: float | None = None) -> list[dict]:
    """Every file family born in the last `hours` under the state roots, with files per day at that pace.

    The 30-day family table and yesterday's _delete intake both lag a writer fix by days; this is the number the fix
    is judged by in the same hour (2026-11-13: counted by hand to learn which of the day's writer fixes held)."""
    now = now or _now()
    roots = roots or [os.path.join(HUB, r) for r in (*HUB_STATE, "_bus", "_inbox", "_temp")]
    rows = []
    for root in roots:
        if os.path.isdir(root):
            rows += [dict(r, cwd=_rel(root), per_day=round(r["n"] * 24 / hours))
                     for r in born(root, {}, set(), now, hours / 24, raw=True, family_min=2)]
    return sorted(rows, key=lambda r: (-r["n"], -r["bytes"]))


# ------------------------------------------------------------------ DUP: the same bytes kept in two places
def _sig(path: str, size: int) -> str:
    import hashlib
    h = hashlib.sha256(str(size).encode())
    with open(path, "rb") as fh:
        h.update(fh.read(DUP_CHUNK))
        if size > 2 * DUP_CHUNK:
            fh.seek(size - DUP_CHUNK)
            h.update(fh.read(DUP_CHUNK))
    return h.hexdigest()[:32]


def duplicates(roots: list[str], min_bytes: int = DUP_MIN, cap: int = WALK_CAP * 5) -> list[dict]:
    """Groups of files of min_bytes+ with one size and one head/tail hash, largest waste first.

    A group is the same data kept in two places: two cwds each holding a model, a result copied into evidence, a
    store mirrored beside its source. waste = bytes beyond the first copy. Junctions, protected trees, virtualenvs,
    .git and _delete are not walked; hard links to one file count once."""
    by_size: dict = {}
    seen_ids = set()
    for top in roots:
        n = 0
        for root, dirs, files in os.walk(top):
            rel_root = _rel(root)
            dirs[:] = [d for d in dirs if d not in DUP_SKIP and not CACHE_DIR.search(d) and not PROTECTED.search(f"{rel_root}/{d}/")
                       and not _junction(os.path.join(root, d)) and not os.path.exists(os.path.join(root, d, "Local State"))
                       and not _cache_marked(os.path.join(root, d))]
            for name in files:
                path = os.path.join(root, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                n += 1
                ident = (st.st_dev, st.st_ino)
                if st.st_size < min_bytes or (st.st_ino and ident in seen_ids):
                    continue
                seen_ids.add(ident)
                by_size.setdefault(st.st_size, []).append(path)
            if n >= cap:
                break
    groups = []
    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        by_sig: dict = {}
        for path in paths:
            try:
                by_sig.setdefault(_sig(path, size), []).append(path)
            except OSError:
                continue
        for same in by_sig.values():
            if len(same) >= 2:
                rels = sorted(_rel(p) for p in same)
                groups.append({"bytes": size, "copies": len(same), "waste": size * (len(same) - 1), "files": rels[:8],
                               "cwds": sorted({r.split("/")[0] for r in rels})})
    return sorted(groups, key=lambda g: -g["waste"])


def _git_tracked(cwd: str) -> set:
    try:
        run = subprocess.run(["git", "-C", cwd, "ls-files"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=120, creationflags=NW)
    except (OSError, subprocess.SubprocessError):
        return set()
    return {os.path.normcase(os.path.join(cwd, x)) for x in run.stdout.splitlines()} if run.returncode == 0 else set()


# ------------------------------------------------------------------ APPLY
def quarantine(path: str, now: float | None = None, bucket: str = "f1s-reuse") -> str | None:
    """Rename into _delete/<date>-<bucket>/<same relative path>; None when the move is refused."""
    rel = _rel(path)
    if rel.startswith("..") or PROTECTED.search(rel) or not os.path.exists(path) or _junction(path):
        return None
    dest = os.path.join(HUB, "_delete", time.strftime("%Y-%m-%d", time.localtime(now or _now())) + "-" + bucket, *rel.split("/"))
    if os.path.exists(dest):
        return None
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        shutil.move(path, dest)
    except OSError:
        return None
    return _rel(dest)


def apply(report: dict, now: float | None = None, max_moves: int = MAX_MOVES) -> list[dict]:
    moved = []
    for row in report.get("code", []):
        if len(moved) >= max_moves:
            break
        full = os.path.join(HUB, *row["file"].split("/"))
        if row["verdict"] == "JUNK" and os.path.normcase(os.path.dirname(full)) == os.path.normcase(ENGINES):
            dest = quarantine(full, now)
            if dest:
                moved.append({"what": row["file"], "to": dest, "why": "JUNK script: no chat ran it, nothing names it, no test"})
    for row in report.get("stores", []):
        if len(moved) >= max_moves:
            break
        full = os.path.join(HUB, *row["store"].split("/"))
        if "NO_READER" in row["verdict"] and row["auto"] and row["media_share"] < 0.5 and not _tracked(full):
            dest = quarantine(full, now)
            if dest:
                moved.append({"what": row["store"], "to": dest,
                              "why": f"NO_READER store: {row['files']} files, newest {row['newest_days']} d, nothing names it"})
    for row in report.get("born", []):
        if len(moved) >= max_moves:
            break
        if row["verdict"] != "STOPPED" or not stock_auto(row):
            continue
        base = os.path.join(HUB, *row["cwd"].split("/"))
        n = sum(1 for rel in row.get("_files", []) if quarantine(os.path.join(base, *rel.split("/")), now))
        if n:
            moved.append({"what": f"{row['cwd']}/{row['family']}", "to": f"_delete/{time.strftime('%Y-%m-%d', time.localtime(now or _now()))}-f1s-reuse/{row['cwd']}",
                          "why": f"STOPPED family: {n} files, none born for {row['last_h']} h, writer {row['writer']} no longer makes them"})
    return moved


def stock(cwd: str, family: str, do: bool = False, now: float | None = None, bucket: str = "f1s-reuse") -> dict:
    """The untracked files of one family under cwd, whatever their age; moved to _delete when do is set.

    For the hour a writer is fixed: its stock is known to be dead then, a day before the STOPPED verdict can say so."""
    cwd = os.path.abspath(cwd)
    rows = [r for r in born(cwd, {}, _git_tracked(cwd), now, 3650, raw=True, family_min=1) if fnmatch.fnmatchcase(r["family"], family)]
    files = [rel for r in rows for rel in r["_files"]]
    moved = sum(1 for rel in files if quarantine(os.path.join(cwd, *rel.split("/")), now, bucket)) if do else 0
    return {"cwd": _rel(cwd), "family": family, "families": len(rows), "files": len(files), "bytes": sum(r["bytes"] for r in rows), "moved": moved}


def retire(store: str, now: float | None = None, bucket: str = "f1s-reuse", doc: dict | None = None) -> dict:
    """Move one store the last scan judged NO_READER, tracked by git or not: the curator's named decision.

    tick --apply leaves tracked stores alone (someone committed them once); this is the step for the ones a person
    has looked at. A tracked store's deletion still has to be committed (`git add -u`)."""
    rel = _rel(os.path.abspath(store))
    row = next((r for r in (doc if doc is not None else load()).get("stores", []) if r["store"] == rel), None)
    if not row or "NO_READER" not in row["verdict"]:
        return {"store": rel, "moved": None, "why": "the last scan does not list it as NO_READER"}
    full = os.path.join(HUB, *rel.split("/"))
    tracked = _tracked(full)
    return {"store": rel, "moved": quarantine(full, now, bucket), "tracked": tracked, "files": row["files"]}


def stock_auto(row: dict) -> bool:
    """A stopped family's stock moves without a seat only from hub state or a cwd's evidence root."""
    return row.get("cwd") in HUB_STATE or row["family"].split("/")[0] in AUTO_SEAT_STATE


# ------------------------------------------------------------------ STRENGTHEN
def strengthen(code: list[dict]) -> dict:
    keep = [r for r in code if r["verdict"] == "KEEP"]
    slim = lambda r: {"file": r["file"], "cwds": len(r["cwds"]), "chats": r["chats"]}  # noqa: E731
    untested = sorted((r for r in keep if not r["test"] and len(r["cwds"]) >= 3), key=lambda r: (-len(r["cwds"]), -r["chats"]))
    promote = sorted((r for r in keep if not r["file"].startswith("_skill/engines/") and len(r["cwds"]) >= 2), key=lambda r: -len(r["cwds"]))
    top = sorted(keep, key=lambda r: (-len(r["cwds"]), -r["chats"]))
    return {"top": [slim(r) for r in top[:15]], "untested_core": [slim(r) for r in untested[:15]],
            "untested_core_n": len(untested), "promote": [slim(r) for r in promote[:10]]}


# ------------------------------------------------------------------ scan / tick
def scan(cwds: list[str] | None = None, now: float | None = None, doc: dict | None = None) -> dict:
    import f1s_prune as prune
    now = now or _now()
    doc = doc if doc is not None else load()
    use = usage(now=now, cache=doc["usage_cache"])
    corpus = hub_corpus()
    tests = {os.path.basename(p) for pat in (os.path.join(ENGINES, "tests", "*.py"), os.path.join(HUB, "_harness", "tests", "*.py"))
             for p in glob.glob(pat)}
    code = scan_code(glob.glob(os.path.join(ENGINES, "*.py")), use, corpus, commits60(ENGINES), tests, now)
    tokens = set().union(*corpus.values()) if corpus else set()
    roots = [(os.path.join(HUB, r), True) for r in HUB_STATE]
    hub_texts = code_texts([p for p in corpus if p.endswith(".py")])
    hub_tracked = _git_tracked(HUB)
    made = [dict(r, cwd=state) for state in HUB_STATE for r in born(os.path.join(HUB, state), hub_texts, hub_tracked, now)]
    if cwds is None:
        cwds = [*prune.live_cwds(), os.path.join(HUB, "ai_darkhero")]
    for cwd in cwds:
        files = [p for p in prune.py_files(cwd) if os.path.normcase(os.path.dirname(p)) != os.path.normcase(ENGINES)]
        made += [dict(r, cwd=_rel(cwd)) for r in born(cwd, {**hub_texts, **code_texts(files)}, _git_tracked(cwd), now)]
        local = seat_corpus(cwd, files)
        code += scan_code(files, use, {**corpus, **local}, commits60(cwd), {os.path.basename(p) for p in files}, now)
        tokens |= set().union(*local.values()) if local else set()
        roots += [(os.path.join(cwd, r), r in AUTO_SEAT_STATE) for r in SEAT_STATE]
    stores = scan_stores(list(dict.fromkeys(roots)), tokens, now)
    dups = duplicates(list(dict.fromkeys([*cwds, *(os.path.join(HUB, r) for r in HUB_STATE)])))
    return {"at": now, "code": code, "stores": stores, "counts": dict(collections.Counter(r["verdict"] for r in code)),
            "strengthen": strengthen(code), "cwds": [_rel(c) for c in cwds], "dups": dups,
            "born": sorted(made, key=lambda r: (-r["n"], -r["bytes"]))}


def summary(report: dict, moved: list | None = None) -> dict:
    stores, counts = report["stores"], report["counts"]
    return {"at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(report["at"])), "cwds": len(report.get("cwds", [])),
            "keep": counts.get("KEEP", 0), "mid": counts.get("MID", 0), "weak": counts.get("WEAK", 0), "junk": counts.get("JUNK", 0),
            "no_reader": sum("NO_READER" in r["verdict"] for r in stores), "heavy": sum("HEAVY" in r["verdict"] for r in stores),
            "no_ttl": sum("NO_TTL" in r["verdict"] for r in stores), "untested_core": report["strengthen"]["untested_core_n"],
            "born_files": sum(r["n"] for r in report.get("born", []) if r["verdict"] != "STOPPED"),
            "born_families": sum(r["verdict"] != "STOPPED" for r in report.get("born", [])),
            "stopped_files": sum(r["n"] for r in report.get("born", []) if r["verdict"] == "STOPPED"),
            "dup_groups": len(report.get("dups", [])), "dup_mb": sum(g["waste"] for g in report.get("dups", [])) // 1_000_000,
            "moved": len(moved or [])}


def _lock() -> bool:
    try:
        if os.path.exists(LOCK) and _now() - os.path.getmtime(LOCK) < 2 * 3600:
            return False
        with open(LOCK, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        return True
    except OSError:
        return False


def tick(do_apply: bool = False, cwds: list[str] | None = None) -> dict:
    if not enabled():
        return {"skipped": "reuse disabled"}
    if not _lock():
        return {"skipped": "another tick is running"}
    try:
        doc = load()
        report = scan(cwds, doc=doc)
        moved = apply(report) if do_apply else []
        gone = {m["what"] for m in moved}
        doc.update(last=summary(report, moved), moved=(doc.get("moved", []) + moved)[-200:], strengthen=report["strengthen"],
                   junk=[r for r in report["code"] if r["verdict"] == "JUNK" and r["file"] not in gone][:300],
                   stores=[r for r in report["stores"] if r["store"] not in gone][:300], dups=report["dups"][:100],
                   born=[{k: v for k, v in r.items() if not k.startswith("_")} for r in report["born"]
                         if f"{r['cwd']}/{r['family']}" not in gone][:300],
                   delete_inflow=delete_inflow())
        doc["last"]["delete_inflow"] = doc["delete_inflow"][0]["files"]
        doc["history"] = (doc["history"] + [doc["last"]])[-HISTORY:]
        save(doc)
        return {"last": doc["last"], "moved": moved}
    finally:
        try:
            os.remove(LOCK)
        except OSError:
            pass


def seat_lines(cwd: str, limit: int = 12) -> list[str]:
    """What f1s_prune's order to a seat adds from the last ledger: its own never-run scripts and unread or heavy stores."""
    doc = load()
    prefix = _rel(cwd) + "/"
    lines = [f"- never run, never named in {DAYS} d (move to C:/ai_workspace/_delete or wire it in): {r['file']}"
             for r in doc.get("junk", []) if r["file"].startswith(prefix)][:limit]
    lines += [f"- store {r['store']}: {r['verdict']} ({r['files']} files, {r['bytes'] // 1_000_000} MB, newest {r['newest_days']} d): "
              "make its writer overwrite one file or stop writing; a TTL only moves the same files into _delete later"
              for r in doc.get("stores", []) if r["store"].startswith(prefix)][:limit]
    lines += [born_line(r) for r in doc.get("born", []) if r.get("cwd") == _rel(cwd)][:limit]
    lines += [f"- the same {g['bytes'] // 1_000_000} MB kept {g['copies']} times ({', '.join(g['files'][:3])}): keep one owner path, "
              "point the other readers at it" for g in doc.get("dups", []) if any(f.startswith(prefix) for f in g["files"])][:limit]
    return lines


def born_line(r: dict) -> str:
    """One per-run family as an instruction aimed at the writer, not at the files."""
    if r["verdict"] == "STOPPED":
        return (f"- {r['n']} files left as {r['family']} ({r['bytes'] // 1000} KB), none born for {r.get('last_h')} h: {r['writer']} stopped "
                "making them and no code reads them; move this stock to C:/ai_workspace/_delete in one step")
    if r["verdict"] == "PER_RUN":
        return (f"- {r['writer']} left {r['n']} files in {BORN_D} d as {r['family']} ({r['bytes'] // 1000} KB) and no other code reads them: "
                "make it overwrite one file (append rows inside it), or return the value without writing; the files then stop appearing")
    return (f"- {r['n']} files in {BORN_D} d as {r['family']} ({r['bytes'] // 1000} KB) that no code writes or reads: a conversation made them "
            "by hand; working files go to the session scratchpad, only the finished result is written into the cwd")


def curator_line() -> str:
    doc = load()
    last = doc.get("last")
    if not last:
        return ""
    core = ", ".join(os.path.basename(r["file"]) for r in (doc.get("strengthen") or {}).get("untested_core", [])[:3])
    heavy = ", ".join(r["store"] for r in doc.get("stores", []) if "HEAVY" in r["verdict"])[:200]
    line = (f"F1S REUSE ({last['at'][:10]}, {last['cwds']} cwds): keep {last['keep']}, junk left {len(doc.get('junk', []))}, "
            f"moved to _delete {last['moved']}; stores no-reader {last['no_reader']}, heavy {last['heavy']}, no-TTL {last['no_ttl']}")
    if heavy:
        line += f"; heavy: {heavy} (fix the writer)"
    if last.get("born_families"):
        line += f"; per-run files nobody reads: {last['born_files']} in {last['born_families']} families ({BORN_D} d), fix each writer (`f1s_reuse.py born`)"
    if last.get("stopped_files"):
        line += f"; {last['stopped_files']} files of stopped writers left as stock (`tick --apply` moves the hub's)"
    if last.get("dup_groups"):
        line += f"; the same data kept twice: {last['dup_mb']} MB in {last['dup_groups']} groups (`f1s_reuse.py dup`)"
    flow = (doc.get("delete_inflow") or [{}])[0]
    if flow.get("files"):
        top = ", ".join(f"{k} {v}" for k, v in sorted(flow["by"].items(), key=lambda kv: -kv[1])[:3])
        line += f"; _delete took {flow['files']} files on {flow['day']} ({top}): every one was made to be thrown away, stop its writer"
    if core:
        line += f"; most-used without a test: {core} ({last['untested_core']} in all), write the first one's test"
    return line + ". `python _skill/engines/f1s_reuse.py status`"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--cwd", nargs="*")
    t = sub.add_parser("tick")
    t.add_argument("--apply", action="store_true")
    sub.add_parser("status")
    b = sub.add_parser("born")
    b.add_argument("--cwd", nargs="*")
    k = sub.add_parser("stock")
    k.add_argument("cwd")
    k.add_argument("family")
    k.add_argument("--apply", action="store_true")
    k.add_argument("--bucket", default="f1s-reuse")
    t = sub.add_parser("retire")
    t.add_argument("store", nargs="+")
    t.add_argument("--bucket", default="f1s-reuse")
    r = sub.add_parser("rate")
    r.add_argument("--hours", type=float, default=6)
    d = sub.add_parser("dup")
    d.add_argument("--min-mb", type=float, default=DUP_MIN / 1_000_000)
    d.add_argument("--cwd", nargs="*")
    a = ap.parse_args(argv)
    if a.cmd == "scan":
        rep = scan(a.cwd or None)
        print(json.dumps({"summary": summary(rep), "strengthen": rep["strengthen"],
                          "junk": [r["file"] for r in rep["code"] if r["verdict"] == "JUNK"][:80],
                          "stores": rep["stores"][:80]}, ensure_ascii=False, indent=1))
    elif a.cmd == "born":
        doc = load()
        if "born" not in doc:
            print(f"born: no ledger at {LEDGER}; run f1s_reuse.py tick first")
            return 2
        rows = doc["born"]
        want = {_rel(c) for c in a.cwd} if a.cwd else None
        if not [r for r in rows if want is None or r.get("cwd") in want]:
            print("born: 0 families")
        for r in rows:
            if want is None or r.get("cwd") in want:
                print(f"{r['verdict']:9} {r['n']:5} {r['bytes'] // 1000:8} KB  last {r.get('last_h', '?'):>6} h  {r.get('cwd', '')}: {r['family']}"
                      f"  <- {r['writer'] or 'no code (by hand)'}")
    elif a.cmd == "stock":
        print(json.dumps(stock(a.cwd, a.family, a.apply, bucket=a.bucket), ensure_ascii=False))
    elif a.cmd == "retire":
        for one in a.store:
            print(json.dumps(retire(one, bucket=a.bucket), ensure_ascii=False))
    elif a.cmd == "rate":
        rows = rate(a.hours)
        print(f"{sum(r['n'] for r in rows)} files born in {a.hours:g} h in {len(rows)} families ({sum(r['per_day'] for r in rows)}/day at this pace)")
        for r in rows[:40]:
            print(f"{r['n']:5} {r['per_day']:6}/day {r['bytes'] // 1000:8} KB  {r['cwd']}: {r['family']}")
    elif a.cmd == "dup":
        if a.cwd:
            groups = duplicates(a.cwd, int(a.min_mb * 1_000_000))
        else:
            groups = load().get("dups", [])
        print(f"{len(groups)} groups, {sum(g['waste'] for g in groups) // 1_000_000} MB beyond the first copy")
        for g in groups[:40]:
            print(f"{g['waste'] // 1_000_000:7} MB  x{g['copies']}  {' | '.join(g['files'][:4])}")
    elif a.cmd == "tick":
        print(json.dumps(tick(a.apply), ensure_ascii=False, indent=1))
    else:
        doc = load()
        if doc.get("last"):
            print(curator_line())  # first line carries "(N in all)" for yin-yang verifiers
        print(json.dumps({k: doc.get(k) for k in ("last", "moved", "strengthen", "junk", "stores", "history")}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
