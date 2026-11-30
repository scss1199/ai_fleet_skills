#!/usr/bin/env python3
"""webops_auto.py -- one-call FORCED web-ops logging primitive (strengthening #1). Engines/skills wrap a fetch
with this so the web-ops ledger fills WITHOUT anyone remembering to log. 0-token; delegates to webops_log.py.
The whole point: voluntary logging is the weakest link (same lesson as the PPTT autoreport) -> make it automatic.

Use as a context manager (default outcome = failure unless .ok() is called):
    from webops_auto import logged
    with logged(url, "fetch_html", rung=0) as w:
        data = urllib.request.urlopen(req).read()
        w.ok()                       # mark success; optionally w.ok(k_claude=0)

Or as a decorator on a fetch function whose return is truthy on success:
    from webops_auto import logged_call
    @logged_call("search", rung=0, domain_from=lambda a, kw: a[0])
    def websearch(query): ...
"""
import os
import re
import sys
import time
import functools

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _domain(s):
    s = str(s or "")
    m = re.search(r"https?://([^/\s]+)", s)
    return (m.group(1) if m else s).lower()[:120] or "unknown"


def _emit(domain, goal_kind, rung, ok, k_claude, t_s, note):
    try:
        import contextlib
        import webops_log
        # cmd_log is the CLI's print path; as a library call its line went to stdout and corrupted the
        # `distill-url.py --json` document (ai_trader 2026-10-15). Log lines belong on stderr.
        with contextlib.redirect_stdout(sys.stderr):
            webops_log.cmd_log(_domain(domain), goal_kind, rung, 1 if ok else 0, k_claude, t_s, note)
    except Exception:
        pass  # logging must NEVER break the fetch it wraps


class logged(object):
    def __init__(self, domain, goal_kind, rung=0, note=""):
        self.domain = domain; self.goal_kind = goal_kind; self.rung = rung; self.note = note
        self._ok = False; self._k = 0; self.t0 = None

    def ok(self, k_claude=0, note=None):
        self._ok = True; self._k = k_claude
        if note is not None:
            self.note = note
        return self

    def __enter__(self):
        try:
            self.t0 = time.time()
        except Exception:
            self.t0 = None
        return self

    def __exit__(self, exc_type, exc, tb):
        dt = 0.0
        try:
            if self.t0 is not None:
                dt = time.time() - self.t0
        except Exception:
            dt = 0.0
        note = self.note if exc is None else ("EXC:%s %s" % (exc_type.__name__ if exc_type else "?", self.note))
        _emit(self.domain, self.goal_kind, self.rung, self._ok and exc is None, self._k, dt, note)
        return False  # never swallow the wrapped exception


def logged_call(goal_kind, rung=0, domain_from=None, note=""):
    def deco(fn):
        @functools.wraps(fn)
        def wrap(*a, **kw):
            dom = "unknown"
            try:
                dom = domain_from(a, kw) if domain_from else (a[0] if a else "unknown")
            except Exception:
                dom = "unknown"
            t0 = time.time(); ok = False; res = None
            try:
                res = fn(*a, **kw); ok = bool(res); return res
            finally:
                try:
                    _emit(dom, goal_kind, rung, ok, 0, time.time() - t0, note)
                except Exception:
                    pass
        return wrap
    return deco
