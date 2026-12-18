#!/usr/bin/env python3
"""f1s_prune.py -- Axiom's standard applied to every F1S flow and skill: a claim with no checker is pruned, code that
nothing calls is removed, code that exists twice is merged -- mechanically, test-gated, in parallel across the cwds.

operator 2026-11-09: 「把所有 f1s 的流程與所有技能平行地使用 axiom 的概念去嚴格推理、去蕪存菁、程式碼優化，並將這個過程
成為一個全自動流程跟著 tray 跑 … 直接試在目前正在跑的各 cwd 任務」.

Why mechanical first: f1s_formalize's live run (86 elements) showed the corpus is 62% procedure, and free models turn
invariants into look-alike proofs. Axiom's lesson is not "write Lean"; it is "nothing counts until a machine checked
it". For skills and code the machines that check are: the Python AST (dead and duplicate code), ruff, the test suite,
transcript counts (a skill nobody loads), and path existence (a rule line that names a checker). Lean stays the gate
for invariants (f1s_formalize); the free pool is asked only for judgement calls, never for the verdict.

  SKILLS   per <cwd>/.claude/skills/*/SKILL.md (hub: _skill/fleet-skills): loads in the last 30 days of every
           transcript, bytes, rule lines, and how many rule lines carry a binding (an existing .py / .json / .lean /
           test path or a PROOF rule id). verdict DEAD (0 loads, nothing references it) / TRIM (unbound rule lines)
           / KEEP.
  CODE     per .py: functions that nothing in the workspace references (dead), function bodies that appear in two
           files (duplicate), ruff findings, and whether any test imports the module.
  APPLY    only what a machine can both find and check: `ruff --fix` for unused imports/variables, and removal of a
           module-private `_function` with zero references -- each applied, then that module's tests re-run; a red
           test reverts the file byte-for-byte. Everything else becomes a concrete list in a curator order to the
           seat whose chat is running it (curator_orders.issue), so the cwds work in parallel on their own trees.
  MEMORY   per <cwd>'s ~/.claude/projects/<cwd>/memory (hub: the curator seat's): .py names a note cites that exist
           nowhere in the hub, notes MEMORY.md does not list, index links to missing notes, index lines on retired
           topics, index bytes. Candidates for the seat's own rewrite/merge pass (dreaming); never deleted here.
  LEDGER   _registry/f1s-prune.json (one file, overwritten); `status` prints the fleet table.

    python f1s_prune.py scan [--cwd PATH ...]          measure only
    python f1s_prune.py tick [--apply] [--orders]       scan every live cwd, apply the safe set on the hub, issue orders
    python f1s_prune.py status
Excluded always: quant / fracdigi / _secrets / env / .env / handed-off ai_accountancy / _delete / node_modules / .git.
"""
from __future__ import annotations

import argparse
import ast
import collections
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import COMMON as HUB, REGISTRY  # noqa: E402

LEDGER = os.path.join(REGISTRY, "f1s-prune.json")
LOCK = os.path.join(REGISTRY, "f1s-prune.lock")
PROJECTS = os.path.expanduser(r"~\.claude\projects")
EXCLUDE_DIR = re.compile(r"(^|[\\/])(quant|fracdigi|_secrets|env|\.env|ai_accountancy|ai_fleet_skills|\.agents|worktrees|runtime|evidence|_delete|node_modules|\.git|__pycache__|\.venv|venv|site-packages|_downloads|_logs)([\\/]|$)", re.I)
RULE_LINE = re.compile(r"^\s*[-*]\s+.*(禁|不准|不得|一律|必須|永不|嚴禁|never|must|always|only|forbid)", re.I)
BINDING = re.compile(r"[\w./\\-]+\.(py|json|lean|md|yaml|yml|js|ts|ps1)\b|\b(test_\w+|PROOF|Lean|leanctl|f1s_\w+|zt-\w+|ztm-\w+)\b")
SKILL_LOAD = re.compile(r'"name":\s*"Skill".{0,400}?"skill":\s*"([^"]+)"')
DAYS = 30
MAX_FILE_BYTES = 400_000
PRUNE_SCHEMA = "f1s-prune/1"
NW = 0x08000000 if os.name == "nt" else 0


def _console_python() -> str:
    """python.exe beside pythonw.exe: a pythonw parent has no console, so its console grandchildren (ruff.exe,
    test subprocesses) each open a new Terminal window even under CREATE_NO_WINDOW. A console python started
    with CREATE_NO_WINDOW owns one hidden console that every grandchild inherits (flash_watch 2026-11-10)."""
    exe = sys.executable
    if os.path.basename(exe).lower() == "pythonw.exe":
        twin = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.isfile(twin):
            return twin
    return exe


def _now() -> float:
    return time.time()


def _excluded(path: str) -> bool:
    return bool(EXCLUDE_DIR.search(path))


def _read(path: str) -> str:
    try:
        if os.path.getsize(path) > MAX_FILE_BYTES:
            return ""
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


# --------------------------------------------------------------------------- skills

def _load_cache() -> dict:
    try:
        with open(LEDGER, encoding="utf-8") as fh:
            return json.load(fh).get("loads_cache") or {}
    except (OSError, ValueError):
        return {}


def skill_loads(days: float = DAYS, projects: str = PROJECTS, now: float | None = None, cache: dict | None = None) -> collections.Counter:
    """skill name -> Skill tool calls in every cwd's transcripts modified within `days`.

    `cache` (path -> [mtime, size, {skill: n}]) is updated in place so an unchanged transcript is never re-read:
    the transcript corpus is several GB and a cold pass takes minutes."""
    now = now or _now()
    cut = now - days * 86400
    loads: collections.Counter = collections.Counter()
    cache = cache if cache is not None else {}
    seen = set()
    for path in glob.glob(os.path.join(projects, "*", "*.jsonl")):
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_mtime < cut:
            continue
        seen.add(path)
        hit = cache.get(path)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            loads.update(hit[2])
            continue
        found: collections.Counter = collections.Counter()
        try:
            with open(path, "rb") as fh:
                for line in fh:
                    if b'"Skill"' in line:
                        for m in SKILL_LOAD.finditer(line.decode("utf-8", "replace")):
                            found[m.group(1).split(":")[-1]] += 1
        except OSError:
            continue
        cache[path] = [st.st_mtime, st.st_size, dict(found)]
        loads.update(found)
    for stale in [k for k in cache if k not in seen]:
        del cache[stale]
    return loads


def _is_hub(cwd: str) -> bool:
    return os.path.normcase(os.path.abspath(cwd)) == os.path.normcase(os.path.abspath(HUB))


def skill_dirs(cwd: str) -> list[str]:
    """Skill folders this cwd owns. A seat's .claude/skills is usually a junction to the shared fleet skills: those are
    the hub's to judge (once), so a seat scan skips any skill dir or skill folder that resolves outside its own tree."""
    cands = [os.path.join(cwd, ".claude", "skills")]
    if _is_hub(cwd):
        cands = [os.path.join(cwd, "_skill", "fleet-skills"), os.path.join(cwd, "ai_darkhero", ".claude", "skills")]
    out, seen = [], set()
    for d in cands:
        key = os.path.normcase(os.path.realpath(d))
        if os.path.isdir(d) and key not in seen and (_is_hub(cwd) or _inside(key, cwd)):
            seen.add(key)
            out.append(d)
    return out


def _inside(real: str, cwd: str) -> bool:
    return real.startswith(os.path.normcase(os.path.realpath(cwd)) + os.sep)


def skill_files(cwd: str) -> list[str]:
    """Every owned SKILL.md, once: for a seat only folders that really live under it (not junctions to fleet skills)."""
    out, seen = [], set()
    for d in skill_dirs(cwd):
        for sp in sorted(glob.glob(os.path.join(d, "*", "SKILL.md"))):
            key = os.path.normcase(os.path.realpath(sp))
            if key in seen or (not _is_hub(cwd) and not _inside(key, cwd)):
                continue
            seen.add(key)
            out.append(sp)
    return out


def code_roots(cwd: str) -> list[str]:
    """The hub's own code is its shared engines, the Lean kernel bindings and the curator seat; a seat is one tree."""
    if _is_hub(cwd):
        roots = [os.path.join(cwd, "_skill", "engines"), os.path.join(cwd, "_skill", "fleet-skills"),
                 os.path.join(cwd, "_lean", "fames"), os.path.join(cwd, "ai_darkhero")]
        return [r for r in roots if os.path.isdir(r)]
    return [cwd]


def scan_skill(path: str, loads: collections.Counter, corpus: str) -> dict:
    text = _read(path)
    name = os.path.basename(os.path.dirname(path))
    rules = [ln.strip() for ln in text.splitlines() if RULE_LINE.match(ln)]
    unbound = [r for r in rules if not BINDING.search(r)]
    referenced = corpus.count(name) > 1          # its own SKILL.md names it once; anything else is a reference
    n = loads.get(name, 0)
    if n == 0 and not referenced:
        verdict = "DEAD"
    elif unbound and len(unbound) * 2 > max(1, len(rules)):
        verdict = "TRIM"
    else:
        verdict = "KEEP"
    return {"skill": name, "path": path, "bytes": len(text.encode("utf-8")), "loads_30d": n, "referenced": referenced,
            "rules": len(rules), "unbound_rules": len(unbound), "unbound_sample": [u[:140] for u in unbound[:5]], "verdict": verdict}


# --------------------------------------------------------------------------- code

def _reparse(path: str) -> bool:
    """A symlink or an NTFS junction: walking through it would count the target's files twice."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return os.path.islink(path) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _git_ignored(top: str, paths: list[str]) -> set[str]:
    """Paths under `top` that are not shipped code: gitignored, or untracked (never added; jci_taipei 2026-11-10 order 28
    still counted a duplicate only in its untracked _work/ scratch), so two checkouts of one commit scan alike. Tracked
    files are never reported by either git call. Not a git tree, no git, or a timeout: empty set (fail-open to the walk)."""
    if not paths:
        return set()
    out: set[str] = set()
    try:
        p = subprocess.run(["git", "-C", top, "check-ignore", "--stdin", "-z"], input="\0".join(paths) + "\0",
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, creationflags=NW)
        if p.returncode not in (0, 1):
            return set()
        out.update(os.path.normcase(x) for x in p.stdout.split("\0") if x)
        q = subprocess.run(["git", "-C", top, "ls-files", "--others", "--exclude-standard", "-z"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, creationflags=NW)
        if q.returncode == 0:
            root = subprocess.run(["git", "-C", top, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=60, creationflags=NW).stdout.strip() or top
            untracked = {os.path.normcase(os.path.realpath(os.path.join(root, x))) for x in q.stdout.split("\0") if x}
            out.update(os.path.normcase(x) for x in paths if os.path.normcase(os.path.realpath(x)) in untracked)
    except (OSError, subprocess.SubprocessError):
        return set()
    return out


def py_files(cwd: str, limit: int = 3000) -> list[str]:
    out, seen = [], set()
    for top in code_roots(cwd):
        found = []
        for root, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if not _excluded(os.path.join(root, d)) and not _reparse(os.path.join(root, d))]
            found.extend(os.path.join(root, f) for f in files if f.endswith(".py"))
        ignored = _git_ignored(top, found)
        for full in found:
            key = os.path.normcase(os.path.realpath(full))
            if key in seen or os.path.normcase(full) in ignored:
                continue
            seen.add(key)
            out.append(full)
            if len(out) >= limit:
                return out
    return out


def _body_hash(node: ast.AST) -> str:
    """Hash of a function body with names of arguments kept and docstrings dropped: two files sharing it copy-pasted."""
    body = list(node.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]
    dump = "\n".join(ast.dump(b, annotate_fields=False, include_attributes=False) for b in body)
    return hashlib.sha1(dump.encode("utf-8")).hexdigest()[:12] if len(dump) > 400 else ""


_HASH_WORD = re.compile(r"sha256|sha1|hashlib|_file_sha")
_PIN_DICT = re.compile(r"""["']([\w./\\-]+\.py)["']\s*:\s*["'][0-9a-f]{40,64}["']""")
_PIN_LIST_NAME = re.compile(r"(^|_)(CODE|BOUND|GATE|PINNED)_FILES$|_identity$", re.I)


def pinned_files(texts: dict[str, str]) -> set[str]:
    """Files whose bytes a registered hash covers, so deleting or merging a function there changes the pin and retires stored
    rows (ai_trader orders 93/94/106: the order's own gate forbade every item, every time). Three forms: a "path.py": "<sha>"
    literal anywhere (a test pinning file hashes); a module-level CODE_FILES / BOUND_FILES / GATE_FILES / *_identity list
    naming the file; a module that hashes itself (a hashing function that reads __file__, or a module constant naming its
    own path plus a hash call — design_sha256 over the text before 'def run(')."""
    refs: set[str] = set()
    pinned: set[str] = set()
    for path, src in texts.items():
        refs.update(m.group(1) for m in _PIN_DICT.finditer(src))
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError):
            continue
        own = os.path.basename(path)
        hashes = bool(_HASH_WORD.search(src))
        for node in tree.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                names = [t.id for t in targets if isinstance(t, ast.Name)]
                v = node.value
                if any(_PIN_LIST_NAME.search(n) for n in names) and isinstance(v, (ast.Tuple, ast.List, ast.Set)):
                    refs.update(e.value for e in v.elts if isinstance(e, ast.Constant) and isinstance(e.value, str))
                if hashes and isinstance(v, ast.Constant) and isinstance(v.value, str) \
                        and v.value.replace("\\", "/").rsplit("/", 1)[-1] == own:
                    pinned.add(path)
            elif hashes and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                seg = ast.get_source_segment(src, node) or ""
                if "__file__" in seg and _HASH_WORD.search(seg):
                    pinned.add(path)
    tails = {"/" + r.replace("\\", "/").lstrip("./").lower() for r in refs if r.endswith(".py")}
    for path in texts:
        norm = "/" + path.replace("\\", "/").lower()
        if any(norm.endswith(t) for t in tails):
            pinned.add(path)
    return pinned


def scan_code(files: list[str]) -> dict:
    """dead functions (zero references outside their own def), duplicate bodies, modules without a test. Findings inside a
    hash-pinned file (pinned_files) go to `pinned`, not dead/duplicates: they are not actionable."""
    defs: dict[str, list[tuple[str, int, bool, str]]] = collections.defaultdict(list)   # name -> [(file, line, private, bodyhash)]
    texts: dict[str, str] = {}
    for path in files:
        src = _read(path)
        if not src:
            continue
        texts[path] = src
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError):
            continue
        # module-level functions only: a method may override a framework callback (do_GET, handle_data) that
        # nothing in this tree names, and a nested def is scoped to its parent
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("__") \
                    and not node.name.startswith("pytest_") and not node.decorator_list:
                defs[node.name].append((path, node.lineno, node.name.startswith("_"), _body_hash(node)))
    tokens = collections.Counter(re.findall(r"\w+", "\n".join(texts.values())))   # one pass; a name's refs = its token count
    counts = {name: tokens.get(name, 0) for name in defs}
    test_words = {p: set(re.findall(r"\w+", t)) | set(re.findall(r"\w[\w-]*\w", t)) for p, t in texts.items() if os.path.basename(p).startswith("test_")}
    dead, dup = [], []
    by_hash: dict[str, list] = collections.defaultdict(list)
    for name, rows in defs.items():
        refs = counts[name] - len(rows)           # each def line names it once
        for path, line, private, h in rows:
            if refs <= 0 and name not in ("main", "tick", "status", "run", "test", "setup", "teardown") and not name.startswith("test_"):
                dead.append({"file": path, "line": line, "name": name, "private": private, "tests_module": _test_for(path, test_words)})
            if h:
                by_hash[h].append((path, line, name))
    for h, rows in by_hash.items():
        if len({r[0] for r in rows}) > 1:
            dup.append({"hash": h, "names": sorted({r[2] for r in rows}), "where": [f"{p}:{ln}" for p, ln, _ in rows[:6]],
                        "files": sorted({r[0] for r in rows})})
    pins = pinned_files(texts)
    pinned = [dict(d, kind="dead") for d in dead if d["file"] in pins]
    pinned += [dict(d, kind="duplicate") for d in dup if pins.issuperset(d["files"])]
    dead = [d for d in dead if d["file"] not in pins]
    dup = [d for d in dup if not pins.issuperset(d["files"])]
    untested = sorted(p for p in texts if "tests" not in p.replace("\\", "/").split("/") and not os.path.basename(p).startswith("test_")
                      and os.path.basename(p) != "__init__.py" and not _test_for(p, test_words))
    return {"files": len(texts), "dead": dead, "duplicates": dup, "untested": untested, "pinned": pinned}


def _test_for(path: str, test_words: dict[str, set]) -> str:
    """The test module that gates `path`: named after it, else the nearest one (same tree first) that names its stem."""
    stem = os.path.splitext(os.path.basename(path))[0]
    tree = os.path.normcase(os.path.dirname(path))
    by_name, same_tree, anywhere = "", "", ""
    for p, words in test_words.items():
        if stem in os.path.basename(p) or stem.replace("-", "_") in os.path.basename(p):
            by_name = by_name or p
        elif stem in words:
            if os.path.normcase(os.path.dirname(os.path.dirname(p))) == tree or os.path.normcase(os.path.dirname(p)) == tree:
                same_tree = same_tree or p
            else:
                anywhere = anywhere or p
    return by_name or same_tree or anywhere


def ruff_counts(paths: list[str]) -> dict:
    if not paths:
        return {}
    try:
        p = subprocess.run([_console_python(), "-m", "ruff", "check", "--output-format", "json", *paths[:400]], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=300, creationflags=NW)
        rows = json.loads(p.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    return dict(collections.Counter(r.get("code") for r in rows if isinstance(r, dict)).most_common(12))


# --------------------------------------------------------------------------- one cwd

def external_callers(cwd: str, names: set[str], limit: int = 20000) -> dict[str, str]:
    """name -> a file in another seat that imports this cwd's package and names it. A public function nothing in its
    own tree calls can still be another seat's import (ai_metadata 8c8e30f0 dropped set_idle_priority, which
    ai_theater imports at module scope: ImportError on its gate, worker and phase2)."""
    pkg = os.path.basename(os.path.normpath(cwd))
    if not names or _is_hub(cwd):
        return {}
    found: dict[str, str] = {}
    seen = 0
    for sib in sorted(glob.glob(os.path.join(HUB, "*"))):
        if not os.path.isdir(sib) or os.path.normcase(sib) == os.path.normcase(os.path.normpath(cwd)) or _excluded(sib + os.sep):
            continue
        for root, dirs, files in os.walk(sib):
            dirs[:] = [d for d in dirs if not _excluded(os.path.join(root, d)) and not _reparse(os.path.join(root, d))]
            for f in files:
                if not f.endswith(".py"):
                    continue
                seen += 1
                if seen > limit:
                    return found
                path = os.path.join(root, f)
                src = _read(path)
                if pkg not in src:
                    continue
                for name in names.intersection(re.findall(r"\w+", src)) - found.keys():
                    found[name] = path
    return found


# --------------------------------------------------------------------------- memory (dreaming lens)
# Anthropic 2026-11-06 'dreaming': fewer, corrected memory notes beat more. Nothing checked a seat's memory against the
# tree, so notes kept naming engines that no longer exist. Mechanical only: a candidate list for the seat's own session,
# never an automatic delete or rewrite.

MEM_PY_REF = re.compile(r"(?<![\w.-])([A-Za-z_][\w-]*\.py)\b")
MEM_INDEX_LINK = re.compile(r"\]\(([^)\s]+\.md)\)")
MEM_RETIRED = re.compile(r"\b(REMOVED|retired|dismantled|parked|obsolete)\b|退役|已移除", re.I)
_PY_NAMES: set[str] | None = None


def memory_dir(cwd: str) -> str:
    """The Claude memory folder for a cwd; the hub root is judged through the curator seat's memory."""
    seat = "ai_darkhero" if _is_hub(cwd) else os.path.basename(os.path.normpath(cwd))
    return os.path.join(PROJECTS, "C--ai-workspace-" + seat.replace("_", "-"), "memory")


def py_names() -> set[str]:
    """Lower-cased basenames of every .py under the hub (excluded dirs pruned), built once per process."""
    global _PY_NAMES
    if _PY_NAMES is None:
        names = set()
        for root, dirs, files in os.walk(HUB):
            dirs[:] = [d for d in dirs if not re.fullmatch(r"_delete|node_modules|\.git|__pycache__|\.venv|venv|site-packages|quant|fracdigi|_secrets|env|\.env", d, re.I)]
            names.update(f.lower() for f in files if f.endswith(".py"))
        _PY_NAMES = names
    return _PY_NAMES


def scan_memory(mem: str, names: set[str]) -> dict:
    """Dead .py refs per note, notes the index does not list, index links to missing notes, index lines on retired topics."""
    files = sorted(f for f in os.listdir(mem) if f.endswith(".md") and f != "MEMORY.md") if os.path.isdir(mem) else []
    index = _read(os.path.join(mem, "MEMORY.md"))
    linked = set(MEM_INDEX_LINK.findall(index))
    dead = []
    for f in files:
        refs = sorted({n for n in MEM_PY_REF.findall(_read(os.path.join(mem, f))) if n.lower() not in names})
        if refs:
            dead.append({"file": f, "refs": refs})
    retired = [ln.strip()[:120] for ln in index.splitlines() if MEM_INDEX_LINK.search(ln) and MEM_RETIRED.search(ln)]
    return {"dir": mem, "notes": len(files), "index_bytes": os.path.getsize(os.path.join(mem, "MEMORY.md")) if index else 0,
            "dead_ref_files": len(dead), "dead_refs": sum(len(d["refs"]) for d in dead), "dead_list": dead[:40],
            "unindexed": [f for f in files if f not in linked][:40],
            "broken_index": sorted(x for x in linked if not os.path.isfile(os.path.join(mem, x)))[:40],
            "retired_indexed": retired[:20]}


def scan_cwd(cwd: str, loads: collections.Counter | None = None, with_ruff: bool = True) -> dict:
    loads = loads if loads is not None else skill_loads()
    files = py_files(cwd)
    skills = []
    corpus_parts = [_read(p)[:20000] for p in files[:400]]
    owned = skill_files(cwd)
    corpus_parts.extend(_read(sp) for sp in owned)
    corpus = "\n".join(corpus_parts)
    for sp in owned:
        skills.append(scan_skill(sp, loads, corpus))
    code = scan_code(files)
    callers = external_callers(cwd, {d["name"] for d in code["dead"] if not d["private"]})
    code["dead"] = [d for d in code["dead"] if d["name"] not in callers]
    code["ruff"] = ruff_counts(files) if with_ruff else {}
    mem = memory_dir(cwd)
    memory = scan_memory(mem, py_names()) if os.path.isdir(mem) else {}
    return {"cwd": cwd, "memory": memory, "scanned": time.strftime("%Y-%m-%dT%H:%M:%S"), "skills": skills,
            "skill_verdicts": dict(collections.Counter(s["verdict"] for s in skills)),
            "code": {"files": code["files"], "dead": len(code["dead"]), "dead_private": sum(1 for d in code["dead"] if d["private"]),
                     "duplicates": len(code["duplicates"]), "pinned": len(code["pinned"]), "untested": len(code["untested"]),
                     "ruff": code["ruff"]},
            "external_callers": callers, "dead_list": code["dead"][:60], "dup_list": code["duplicates"][:30], "untested_list": code["untested"][:40]}


# --------------------------------------------------------------------------- safe apply (hub only, test-gated)

def _pytest(test_path: str, cwd: str) -> bool:
    try:
        p = subprocess.run([_console_python(), "-m", "pytest", test_path, "-q", "-p", "no:cacheprovider", "-x"], cwd=cwd, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=600, creationflags=NW,
                           env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        return p.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def remove_function(src: str, name: str, line: int) -> str | None:
    """Source without the function whose def starts at `line` (1-based); None when it cannot be located cleanly."""
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name and node.lineno == line:
            start = (node.decorator_list[0].lineno if node.decorator_list else node.lineno) - 1
            end = node.end_lineno
            lines = src.splitlines(keepends=True)
            while end < len(lines) and not lines[end].strip():
                end += 1
            out = "".join(lines[:start] + lines[end:])
            try:
                ast.parse(out)
            except (SyntaxError, ValueError):
                return None
            return out
    return None


def apply_safe(report: dict, cwd: str, max_changes: int = 12) -> list[dict]:
    """Remove dead module-private functions whose module has a test; keep only when that test file is green after."""
    done = []
    for d in report.get("dead_list", []):
        if len(done) >= max_changes:
            break
        if not d.get("private") or not d.get("tests_module"):
            continue
        path = d["file"]
        before = _read(path)
        after = remove_function(before, d["name"], d["line"])
        if not after or after == before:
            continue
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(after)
        ok = _pytest(d["tests_module"], os.path.dirname(d["tests_module"]) if os.path.isdir(os.path.dirname(d["tests_module"])) else cwd)
        if not ok:
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(before)
        done.append({"file": path, "name": d["name"], "line": d["line"], "kept": ok, "test": d["tests_module"]})
    return done


def released_files(manifest: str | None = None) -> set[str]:
    """Files the FAMES release owns (normcased absolute paths): an edit outside ship-f1s.py turns fames-converge red
    (UNKNOWN_LOCAL_CHANGES, _llm.py 2026-12-18), so APPLY leaves them alone. An unreadable manifest raises: no list, no edit."""
    with open(manifest or os.path.join(HUB, "_registry", "fames-runtime-release.json"), encoding="utf-8") as fh:
        rel = json.load(fh)["installed_manifest"]["files"]
    return {os.path.normcase(os.path.abspath(os.path.join(HUB, f))) for f in rel}


def ruff_fix(paths: list[str]) -> int:
    """Unused imports / variables only (F401, F841): the fix is the deletion the kernel of Python already allows."""
    if not paths:
        return 0
    try:
        p = subprocess.run([_console_python(), "-m", "ruff", "check", "--fix", "--select", "F401,F841", "--output-format", "json", *paths[:400]],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300, creationflags=NW)
        return len(json.loads(p.stdout or "[]"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


# --------------------------------------------------------------------------- orders to the running cwds

def order_text(rep: dict) -> str:
    sk = [s for s in rep["skills"] if s["verdict"] != "KEEP"]
    lines = [f"F1S prune (Axiom standard: nothing counts until a machine checked it) for {rep['cwd']}:",
             f"code: {rep['code']['dead']} functions nothing references ({rep['code']['dead_private']} private), "
             f"{rep['code']['duplicates']} function bodies duplicated across files, {rep['code']['untested']} modules without a test, ruff {rep['code']['ruff']}; "
             f"{rep['code'].get('pinned', 0)} more sit in hash-pinned files and are not listed (deleting them retires registered rows).",
             f"skills: {rep['skill_verdicts']}."]
    for d in rep["dead_list"][:15]:
        lines.append(f"- dead: {d['file']}:{d['line']} {d['name']}()")
    for d in rep["dup_list"][:8]:
        lines.append(f"- duplicate body {d['hash']}: {', '.join(d['names'])} at {'; '.join(d['where'][:3])}")
    for s in sk[:10]:
        lines.append(f"- skill {s['skill']}: {s['verdict']} (loads 30d {s['loads_30d']}, unbound rules {s['unbound_rules']}/{s['rules']})")
    mem = rep.get("memory") or {}
    if mem.get("dead_refs") or mem.get("broken_index"):
        lines.append(f"memory {mem['dir']}: {mem['notes']} notes, index {mem['index_bytes']} B, {mem['dead_refs']} .py names in "
                     f"{mem['dead_ref_files']} notes exist nowhere in the hub, {len(mem['unindexed'])} notes not in MEMORY.md, "
                     f"{len(mem['broken_index'])} index links to missing notes, {len(mem['retired_indexed'])} index lines on retired topics.")
        for d in mem["dead_list"][:10]:
            lines.append(f"- memory {d['file']}: {', '.join(d['refs'][:6])}")
    try:
        import f1s_reuse
        lines.extend(f1s_reuse.seat_lines(rep["cwd"]))          # produced-only scripts and unread stores in this cwd
    except Exception:  # noqa: BLE001 - the reuse ledger is optional context
        pass
    lines.append("Do: delete every dead function the list names unless a caller exists outside this tree (then say which); merge each "
                 "duplicate pair into one helper; for TRIM skills bind each unbound rule line to a checker (test / engine path / PROOF rule) or "
                 "delete the line; for DEAD skills move the folder to _delete/<date>-skills/ and list the destination after: "
                 "the same file count as the source had, or the move is not done (an empty destination = restore from git). Gate: the tree's tests green after each change "
                 "(a red test reverts that change). Memory (dreaming pass, your own session only): rewrite each listed note to the engine that "
                 "replaced it, or merge a retired-topic note into one line of the note that superseded it; a note that records a removal on "
                 "purpose stays and says so. Fewer, corrected notes; never delete unasked. Report the counts after, not the plan; no new .md/.json.")
    return "\n".join(lines)


def live_cwds() -> list[str]:
    """cwds with a transcript touched in the last 2 days (the tasks that are running now)."""
    cut = _now() - 2 * 86400
    out = set()
    for path in glob.glob(os.path.join(PROJECTS, "*", "*.jsonl")):
        try:
            if os.path.getmtime(path) < cut:
                continue
        except OSError:
            continue
        name = os.path.basename(os.path.dirname(path))      # C--ai-workspace-ai-trader
        m = re.match(r"C--ai-workspace-(.+)$", name)
        if m:
            cwd = os.path.join(HUB, m.group(1).replace("-", "_"))
            if os.path.isdir(cwd) and not _excluded(cwd + os.sep) and m.group(1) != "ai-darkhero":   # the curator seat is a hub root
                out.add(cwd)
    return sorted(out)


def _lock() -> bool:
    try:
        with open(LOCK, encoding="utf-8") as fh:
            pid, t0 = fh.read().split()
        import psutil
        if psutil.pid_exists(int(pid)) and _now() - float(t0) < 3600:
            return False
    except (OSError, ValueError, ImportError):
        pass
    with open(LOCK, "w", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()} {_now()}")
    return True


def tick(apply: bool = False, orders: bool = False, cwds: list[str] | None = None) -> dict:
    if not _lock():
        return {"skipped": "another tick holds the lock"}
    try:
        cache = _load_cache()
        loads = skill_loads(cache=cache)
        cwds = cwds or [HUB] + live_cwds()
        issued = _load_issued()
        ledger = {"schema": PRUNE_SCHEMA, "generated": time.strftime("%Y-%m-%dT%H:%M:%S"), "cwds": {}, "applied": {}, "orders": {},
                  "loads_cache": cache}
        for cwd in cwds:
            rep = scan_cwd(cwd, loads)
            ledger["cwds"][cwd] = rep
            if apply and os.path.normcase(cwd) == os.path.normcase(HUB):
                owned = released_files()
                free = lambda p: os.path.normcase(os.path.abspath(os.path.join(cwd, p))) not in owned  # noqa: E731
                hub_py = [p for p in py_files(cwd) if "tests" not in p.replace("\\", "/").split("/") and free(p)]
                safe = dict(rep, dead_list=[d for d in rep["dead_list"] if free(d["file"])])
                ledger["applied"][cwd] = {"ruff_fixed": ruff_fix(hub_py), "dead_private": apply_safe(safe, cwd)}
            if orders and not _is_hub(cwd):
                ledger["orders"][os.path.basename(cwd)] = _order_seat(cwd, rep, issued)
        ledger["issued"] = issued
        with open(LEDGER, "w", encoding="utf-8") as fh:
            json.dump(ledger, fh, ensure_ascii=False, indent=1)
        return summary(ledger)
    finally:
        try:
            os.remove(LOCK)
        except OSError:
            pass


REISSUE_AFTER_S = 7 * 86400


def _load_issued() -> dict:
    try:
        with open(LEDGER, encoding="utf-8") as fh:
            return json.load(fh).get("issued") or {}
    except (OSError, ValueError):
        return {}


def _fingerprint(rep: dict) -> str:
    fp = f"dead {rep['code']['dead']} dup {rep['code']['duplicates']} skills {sum(1 for s in rep['skills'] if s['verdict'] != 'KEEP')}"
    mem = (rep.get("memory") or {}).get("dead_refs", 0) + len((rep.get("memory") or {}).get("broken_index", []))
    return fp + (f" memory {mem}" if mem else "")


def _order_seat(cwd: str, rep: dict, issued: dict) -> int | str:
    """One order per finding set: nothing to order → 'clean'; an open prune order → 'open'; the same fingerprint already
    ordered within REISSUE_AFTER_S (answered or closed) → 'unchanged' — a seat that answered must not be re-ordered
    every tick for the same numbers (ai_career#14, 2026-11-09)."""
    seat = os.path.basename(cwd)
    fp = _fingerprint(rep)
    if fp == "dead 0 dup 0 skills 0":
        return "clean"
    try:
        import curator_orders
        if any("F1S prune" in (o.get("title") or "") for o in curator_orders.open_orders(seat)):
            return "open"
        last = issued.get(seat) or {}
        if last.get("fingerprint") == fp and _now() - float(last.get("at") or 0) < REISSUE_AFTER_S:
            return "unchanged"
        o = curator_orders.issue(seat, "F1S prune: dead code, duplicates, unbound skill rules", order_text(rep),
                                 cwd=os.path.join(HUB, "ai_darkhero"), routine=True)   # fresh evidence closes it; 1 in 8 reviewed      # the issuer is the curator seat
        issued[seat] = {"fingerprint": fp, "at": _now(), "n": o.get("n")}
        return o.get("n")
    except Exception as exc:  # noqa: BLE001 - an order that cannot be issued is reported, not fatal
        return f"error {type(exc).__name__}"


def summary(ledger: dict) -> dict:
    rows = {}
    for cwd, rep in ledger.get("cwds", {}).items():
        mem = rep.get("memory") or {}
        rows[os.path.basename(cwd)] = {**rep["code"], "skills": rep["skill_verdicts"],
                                       "memory": {k: mem[k] for k in ("notes", "index_bytes", "dead_refs") if k in mem}}
    return {"generated": ledger.get("generated"), "cwds": rows, "applied": ledger.get("applied", {}), "orders": ledger.get("orders", {})}


def status() -> dict:
    try:
        with open(LEDGER, encoding="utf-8") as fh:
            return summary(json.load(fh))
    except (OSError, ValueError):
        return {"generated": None, "cwds": {}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--cwd", nargs="*")
    t = sub.add_parser("tick")
    t.add_argument("--apply", action="store_true")
    t.add_argument("--orders", action="store_true")
    t.add_argument("--cwd", nargs="*")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        out = status()
    elif a.cmd == "scan":
        loads = skill_loads()
        out = {os.path.basename(c): {k: v for k, v in scan_cwd(c, loads).items() if k not in ("skills",)} for c in (a.cwd or [HUB])}
    else:
        out = tick(a.apply, a.orders, a.cwd)
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
