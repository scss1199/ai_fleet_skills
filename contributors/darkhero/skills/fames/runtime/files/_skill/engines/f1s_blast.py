#!/usr/bin/env python3
"""f1s_blast.py -- A48 blast-radius sampling: which commits yin spot-checks first.

Order (operator goal 2026-11-25, pair ai_darkhero/blast): blast score of a commit = files touched x reader count,
red-line paths score highest; yin picks the commits it spot-checks by this score.

    reader count of a file = how many other tracked files in its repo name it (basename, or the module stem for a
                             .py/.rs file), by `git grep -l -F` -- local, deterministic, zero model calls (f1s_map's
                             free-pool quotes can miss a line, so they are not used for a number that ranks commits)
    score(commit)          = files touched x max(1, sum of reader counts); any red-line path -> RED (the maximum)
    spot(rows, k)          = the k highest-scoring commits, red-line ones always included

usage:
  f1s_blast.py score <sha> [--repo DIR]        print {"score", "files", "readers", "red"} as JSON
  f1s_blast.py pick <seat> [--k 3]             rank the commits of the seat's yin rounds, highest first
f1s_yinyang.py records `blast` on every round and prints `YIN SPOT-CHECK` for red or top-ranked commits.
Fail-open: any git error gives score None, never an exception into the caller.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

HUB = Path(__file__).resolve().parents[2]
RED = 10 ** 9
MAX_FILES = 40            # beyond this every further file counts as one reader (a sweep commit is wide already)
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
RED_LINE = re.compile(
    r"(?i)(^|/)(_secrets|secrets|vault|\.ssh)(/|$)|(^|/)\.env($|\.)|\.(pfx|pem|key)$|(^|/)kyloren_quant/|(^|/)quant/"
    r"|(^|/)fracdigi/env/|(^|/)ai_ut/|_registry/hosts\.json$|(^|/)\.claude/settings[^/]*\.json$"
    r"|tray/hw_csv_logger\.py$|logioptionsplus|(^|/)cookies[^/]*$|credential[^/]*\.json$")


def is_red(path: str) -> bool:
    return bool(RED_LINE.search(path.replace("\\", "/")))


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=60, creationflags=NO_WINDOW, check=True).stdout


def needles(path: str) -> list[str]:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    out = [name]
    stem, _, ext = name.rpartition(".")
    if ext in ("py", "rs") and stem and len(stem) >= 4:
        out.append(stem.replace("-", "_") if ext == "py" else stem)
    return list(dict.fromkeys(out))


def readers(repo: Path, path: str) -> int:
    found: set[str] = set()
    for n in needles(path):
        try:
            found |= {l.strip() for l in _git(repo, "grep", "-l", "-F", "-e", n).splitlines() if l.strip()}
        except subprocess.CalledProcessError:   # exit 1 = no match
            continue
    found.discard(path.replace("\\", "/"))
    return len(found)


def score_files(repo: Path, files: list[str]) -> dict:
    files = [f for f in files if f]
    red = [f for f in files if is_red(f)]
    counts = {f: readers(repo, f) for f in files[:MAX_FILES]}
    total = sum(counts.values()) + max(0, len(files) - MAX_FILES)
    score = RED if red else len(files) * max(1, total)
    return {"score": score, "files": len(files), "readers": total, "red": red}


def score(commit: str, repo: Path | None = None) -> dict | None:
    repo = repo or HUB
    try:
        top = Path(_git(repo, "rev-parse", "--show-toplevel").strip())
        files = _git(top, "show", "--name-only", "--format=", commit).splitlines()
    except (subprocess.SubprocessError, OSError):
        return None
    return {"commit": commit, **score_files(top, files)}


def spot(rows: list[dict], k: int = 3) -> list[dict]:
    """The commits yin spot-checks: every red-line one, then the highest scores, k in all (red ones never cut)."""
    scored = {}
    for r in rows:
        b = r.get("blast") or {}
        if r.get("commit") and isinstance(b.get("score"), int):
            scored[r["commit"]] = {"commit": r["commit"], "score": b["score"], "red": b.get("red") or []}
    ranked = sorted(scored.values(), key=lambda x: (-x["score"], x["commit"]))
    reds = [x for x in ranked if x["red"]]
    rest = [x for x in ranked if not x["red"]]
    return reds + rest[:max(0, k - len(reds))]


def flag(row_blast: dict | None, history: list[dict], k: int = 3) -> bool:
    """True = spot-check this commit now: red-line, or its score is within the top k of the history including it."""
    if not row_blast or not isinstance(row_blast.get("score"), int):
        return False
    if row_blast.get("red"):
        return True
    higher = sum(1 for r in history if isinstance((r.get("blast") or {}).get("score"), int)
                 and r["blast"]["score"] > row_blast["score"])
    return higher < k


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("score"); s.add_argument("sha"); s.add_argument("--repo", default=str(HUB))
    p = sub.add_parser("pick"); p.add_argument("seat"); p.add_argument("--k", type=int, default=3)
    a = ap.parse_args(argv)
    if a.cmd == "score":
        res = score(a.sha, Path(a.repo))
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res is not None else 1
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import f1s_yinyang
    rows = [r for r in f1s_yinyang.rows(a.seat) if r.get("kind") == "round"]
    for x in spot(rows, a.k):
        print(json.dumps(x, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
