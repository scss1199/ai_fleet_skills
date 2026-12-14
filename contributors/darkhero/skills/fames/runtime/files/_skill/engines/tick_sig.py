#!/usr/bin/env python3
"""tick_sig.py - stat-signature stamps so a periodic rider can skip work whose inputs did not change.

A rider that re-verifies, re-hashes or re-exports the same bytes every 15 minutes pays for it in CPU and disk
reads.  `sig()` fingerprints a set of files/trees from directory metadata only (name, size, mtime_ns - on Windows
os.scandir returns these without opening a file), `load()/save()` keep the last signature plus a small payload in
_temp/tick-stamps/<name>.json (gitignored, engine-owned, overwritten in place), and `fresh()` bounds how long a
matching signature may be trusted so a change that metadata cannot see is still caught by the next full pass.

This is an ordinary-change detector, not protection against a same-user attacker who forges mtimes.  It must
only gate rider housekeeping; a security gate keeps hashing its own inputs.
"""
from __future__ import annotations

import hashlib
import json
import os
import time

_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
STAMP_DIR = os.path.join(_ROOT, "_temp", "tick-stamps")
SKIP_DIRS = frozenset({"__pycache__", ".git", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis",
                       "node_modules"})


def _walk(path: str, recursive: bool, skip: frozenset, out: list) -> None:
    try:
        entries = list(os.scandir(path))
    except OSError:
        out.append((path, -1, -1))
        return
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                if recursive and entry.name not in skip:
                    _walk(entry.path, True, skip, out)
                continue
            if entry.name.endswith((".pyc", ".pyo")):
                continue
            st = entry.stat(follow_symlinks=False)
            out.append((entry.path, st.st_size, st.st_mtime_ns))
        except OSError:
            out.append((entry.path, -1, -1))


def sig(trees=(), flat=(), files=(), skip=SKIP_DIRS) -> str:
    """sha256 over (path, size, mtime_ns) of every file under `trees` (recursive), directly in `flat` dirs,
    and of the single `files`; a missing path is part of the signature."""
    rows: list = []
    skip = frozenset(skip)
    for path in trees:
        _walk(str(path), True, skip, rows)
    for path in flat:
        _walk(str(path), False, skip, rows)
    for path in files:
        try:
            st = os.stat(str(path))
            rows.append((str(path), st.st_size, st.st_mtime_ns))
        except OSError:
            rows.append((str(path), -1, -1))
    rows.sort()
    digest = hashlib.sha256()
    for row in rows:
        digest.update(repr(row).encode("utf-8", "surrogatepass"))
    return digest.hexdigest()


def _path(name: str) -> str:
    return os.path.join(STAMP_DIR, name + ".json")


def load(name: str) -> dict | None:
    try:
        with open(_path(name), "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def save(name: str, signature: str, payload: dict | None = None) -> None:
    doc = {"sig": signature, "at": time.time(), "payload": payload or {}}
    try:
        os.makedirs(STAMP_DIR, exist_ok=True)
        tmp = _path(name) + ".%d.tmp" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        os.replace(tmp, _path(name))
    except OSError:
        pass


def fresh(doc: dict | None, signature: str, ttl_s: float) -> bool:
    """True when the stamp holds this signature and is younger than ttl_s."""
    if not doc or doc.get("sig") != signature:
        return False
    try:
        age = time.time() - float(doc.get("at"))
    except (TypeError, ValueError):
        return False
    return 0 <= age < ttl_s


def drop(name: str) -> None:
    try:
        os.unlink(_path(name))
    except OSError:
        pass
