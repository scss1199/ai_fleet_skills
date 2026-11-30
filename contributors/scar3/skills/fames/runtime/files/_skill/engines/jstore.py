#!/usr/bin/env python3
# token-class: ZT
"""jstore.py -- one JSONL per table instead of one file per row: readers and resume checks stay keyed, the file count stays flat.

Rows are {"k": key, "v": value}. A key written twice keeps the last value. A torn or blank line (power cut) is skipped, so
that row is redone by whoever keyed on it. Reused from ai_ziyaoastro/runtime/relationship_sources_20261029/jstore.py
(operator 2026-11-02: no cwd piles up per-row files); added here: an append after a torn tail starts on a fresh line, so
the torn row is the only one lost; compact() rewrites a table whose keys were overwritten many times over.
One writer per table; readers may run at the same time.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self._rows: dict | None = None
        self._lines = 0

    def rows(self) -> dict:
        if self._rows is None:
            rows, lines = {}, 0
            try:
                with self.path.open("rb") as fh:   # split on \n only: str.splitlines also breaks inside values
                    for line in fh:
                        lines += 1
                        try:
                            r = json.loads(line.decode("utf-8", errors="replace"))
                        except ValueError:
                            continue
                        if isinstance(r, dict) and "k" in r:
                            rows[r["k"]] = r["v"]
            except OSError:
                pass
            self._rows, self._lines = rows, lines
        return self._rows

    def refresh(self) -> "Store":
        """Bring a loaded table up to date reading only what was appended since the last read (lean-cost 2026-11-20: a
        caller that built a fresh Store per lookup re-parsed the whole 17 MB texts.jsonl for every card, ~100 times a tick).
        Unchanged (mtime_ns, size) = no read. Grown with the old tail bytes intact = read from the old offset. Anything
        else (shrunk, compacted, rewritten) = a full reload, so the rows are exactly what rows() on a fresh Store gives."""
        try:
            st = self.path.stat()
        except OSError:
            self._rows, self._off, self._tail, self._key = {}, 0, b"", None
            return self
        key = (st.st_mtime_ns, st.st_size)
        if self._rows is not None and getattr(self, "_key", None) == key:
            return self
        off = getattr(self, "_off", None)
        if self._rows is None or off is None or st.st_size < off or not self._tail_intact(off):
            self._rows, self._lines = None, 0
            self._off = None
            self._load_from(0, st.st_size)
        else:
            self._load_from(off, st.st_size)
        self._key = key
        return self

    def _tail_intact(self, off: int) -> bool:
        tail = getattr(self, "_tail", b"")
        try:
            with self.path.open("rb") as fh:
                fh.seek(max(0, off - len(tail)))
                return fh.read(len(tail)) == tail
        except OSError:
            return False

    def _load_from(self, start: int, size: int) -> None:
        rows = {} if self._rows is None else self._rows
        lines, consumed, tail = self._lines, start, b""
        try:
            with self.path.open("rb") as fh:
                fh.seek(start)
                data = fh.read(max(0, size - start))
        except OSError:
            data = b""
        pos = 0
        while True:
            nl = data.find(b"\n", pos)
            if nl < 0:
                break                                # a torn tail (no newline yet) stays unread until it is finished
            line = data[pos:nl + 1]
            pos = nl + 1
            lines += 1
            try:
                r = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(r, dict) and "k" in r:
                rows[r["k"]] = r["v"]
        consumed = start + pos
        if pos:
            tail = data[max(0, pos - 64):pos]
        elif start:
            tail = getattr(self, "_tail", b"")
        self._rows, self._lines, self._off, self._tail = rows, lines, consumed, tail

    def __contains__(self, key: str) -> bool:
        return key in self.rows()

    def get(self, key: str, default=None):
        return self.rows().get(key, default)

    def _torn_tail(self) -> bool:
        try:
            with self.path.open("rb") as fh:
                fh.seek(-1, os.SEEK_END)
                return fh.read(1) != b"\n"
        except OSError:                            # missing or empty file
            return False

    @staticmethod
    def _line(key: str, value) -> bytes:
        # backslashreplace: a lone surrogate (from a JSON feed's \ud83d) stays a valid JSON escape instead of raising
        return (json.dumps({"k": key, "v": value}, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace")

    def put(self, key: str, value) -> None:
        """Append one row; never loads the table, so a writer that only appends stays cheap."""
        line = self._line(key, value)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        torn = self._torn_tail()
        with self.path.open("ab") as fh:
            fh.write((b"\n" if torn else b"") + line)
        if self._rows is not None:
            self._rows[key] = value
            self._lines += 1
            self._off = None                        # refresh() will reload fully rather than trust the stale offset

    def compact(self, slack: float = 2.0, min_lines: int = 200) -> bool:
        """Rewrite with one line per key once overwritten rows outnumber live ones `slack` to 1; False = left as is."""
        rows = self.rows()
        if self._lines < min_lines or self._lines <= slack * len(rows):
            return False
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("wb") as fh:
            for key, value in rows.items():
                fh.write(self._line(key, value))
        try:
            os.replace(tmp, self.path)
        except PermissionError:                    # a reader holds it open right now: next tick
            return False
        self._lines = len(rows)
        return True


_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()


def cached(path) -> Store:
    """One Store per path for the life of the process, refreshed (appended rows only) on every call. Read-only use: put()
    on it falls back to a full reload next time."""
    key = str(path)
    with _CACHE_LOCK:
        store = _CACHE.get(key)
        if store is None:
            store = _CACHE[key] = Store(path)
        return store.refresh()
