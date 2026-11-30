#!/usr/bin/env python3
"""webops_log.py -- 0-token web-ops PPTT ledger. Records each web-fetch attempt's rung + outcome + cost so the
MTD+ZTM router learns the per-domain optimal rung over time. Mirrors the PPTT ledger; no LLM, no Claude tokens.

Usage:
  webops_log.py log <domain> <goal_kind> <rung 0-4> <ok 0|1> [k_claude] [t_s] [note...]
  webops_log.py prior <domain>      # -> JSON: best rung (argmax PPTT proxy) + per-rung stats
  webops_log.py report [domain]     # -> per-domain priors (all domains if omitted)
Ledger: %AI_WORKSPACE%\\_logs\\webops\\<domain>.jsonl   (domain sanitized)
CITE: 50-techniques/mtd-ztm-web-ops-hybrid.md (KB 2026.06.09-18)
"""
import os
import sys
import json
import re
import datetime

HUB = os.environ.get("AI_WORKSPACE", r"C:\ai_workspace")
LEDGER = os.path.join(HUB, "_logs", "webops")
TW = 3  # hub time-weight


def _safe(d):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", (d or "unknown")).strip("_").lower() or "unknown"


def _path(domain):
    return os.path.join(LEDGER, _safe(domain) + ".jsonl")


def _rows(domain):
    p = _path(domain)
    out = []
    if os.path.exists(p):
        for ln in open(p, encoding="utf-8"):
            ln = ln.strip()
            if ln:
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
    return out


def cmd_log(domain, goal_kind, rung, ok, k_claude=0, t_s=0.0, note=""):
    os.makedirs(LEDGER, exist_ok=True)
    row = {"ts": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "schema": 1,
           "domain": _safe(domain), "goal_kind": goal_kind, "rung": int(rung), "ok": int(bool(int(ok))),
           "k_claude": int(k_claude or 0), "t_s": round(float(t_s or 0), 1), "note": note}
    with open(_path(domain), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(json.dumps(row, ensure_ascii=False))


def cmd_prior(domain):
    rows = _rows(domain)
    stat = {}
    for r in rows:
        s = stat.setdefault(r.get("rung", 0), {"n": 0, "ok": 0, "k": 0, "t": 0.0})
        s["n"] += 1; s["ok"] += r.get("ok", 0); s["k"] += r.get("k_claude", 0); s["t"] += r.get("t_s", 0)
    best = None
    scored = {}
    for rung, s in sorted(stat.items()):
        p = s["ok"] / s["n"]; k = s["k"] / s["n"]; t = s["t"] / s["n"]
        pptt = p / ((1 + k) * ((1 + t) ** TW))   # PPTT proxy: success per (1+token)*(1+time)^tw
        scored[rung] = {"n": s["n"], "p": round(p, 3), "k_avg": round(k), "t_avg": round(t, 1), "pptt": pptt}
        if best is None or pptt > scored[best]["pptt"]:
            best = rung
    print(json.dumps({"domain": _safe(domain), "best_rung": best, "by_rung": scored,
                      "advice": ("start at rung %s" % best) if best is not None
                      else "no history -> start at rung 0, climb on failure"},
                     ensure_ascii=False, indent=2))


def cmd_report(domain=None):
    if domain:
        cmd_prior(domain); return
    if not os.path.exists(LEDGER):
        print("(no web-ops ledger yet)"); return
    for f in sorted(os.listdir(LEDGER)):
        if f.endswith(".jsonl"):
            cmd_prior(f[:-6])


def main():
    a = sys.argv[1:]
    if not a:
        print(__doc__); return 2
    c = a[0]
    if c == "log" and len(a) >= 5:
        cmd_log(a[1], a[2], a[3], a[4], a[5] if len(a) > 5 else 0, a[6] if len(a) > 6 else 0, " ".join(a[7:]))
    elif c == "prior" and len(a) >= 2:
        cmd_prior(a[1])
    elif c == "report":
        cmd_report(a[1] if len(a) > 1 else None)
    else:
        print(__doc__); return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
