"""f1s_fanout.py — every F1S ship fans out as a self-review order to each live cwd; the answers come back as one table.

operator 2026-11-09: 「ai_darkhero 更新 f1s 後立刻同步到所有不同 cwd 的所有對話中，讓他們各自依照你的方式去審閱自己的
工作與自己的 cwd 內容是否有一樣問題，有則直接修正，最後由這個對話統整回報結果」.

  ship-f1s step 8 → f1s_fanout.ship(version, why, verified_by)
      one curator order per live seat (a conversation touched within LIVE_DAYS, excluding the curator itself):
      "F1S <version> self-review: <why>" — re-read the new contract, run the same mechanical checkers on your own tree
      (f1s_prune.py scan --cwd <seat>), look at your current work for the same class of problem, fix with green tests,
      answer with before/after counts + commit.  f1s_live wakes an idle conversation on a new order; a busy one reads the
      order on its next turn (curator_orders.injection).  A seat with a self-review order still open is not ordered
      twice: the version queues and the next order carries every queued version.
  f1s_control.tick → f1s_fanout.collect()
      per version: answered / open / cannot per seat, into _registry/f1s-fanout.json; curator_orders.injection() shows
      the curator "F1S FAN-OUT <version>: n/m answered …" with the report command, once complete or after REPORT_AFTER_S.
  python f1s_fanout.py report [version]   # the consolidated table (seat, state, counts, commit, evidence)
  python f1s_fanout.py status

Nothing here calls a model; the review itself happens in each seat's own conversation.
Kill switch: _registry/run-until-done.json  "fanout": {"enabled": false}.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import COMMON as HUB, REGISTRY  # noqa: E402

LEDGER = os.path.join(REGISTRY, "f1s-fanout.json")
CONFIG = os.path.join(REGISTRY, "run-until-done.json")
PROJECTS = os.path.expanduser(r"~\.claude\projects")
CURATOR_CWD = os.path.join(HUB, "ai_darkhero")
LIVE_DAYS = 2
REPORT_AFTER_S = 12 * 3600
UNCLAIMED_S = 12 * 3600  # a self-review no conversation picked up in this long is measured by the curator and closed
SWEEP_PER_COLLECT = 3
GAP_S = 6 * 3600         # one self-review wake per seat in this long: later ships queue and ride the next order
TITLE = "F1S {version} self-review"
TITLE_RE = re.compile(r"^F1S (\d+\.\d+\.\d+) self-review")
EXCLUDE = re.compile(r"^(ai[-_]darkhero|quant|fracdigi|ai[-_]accountancy)$", re.I)
COUNT_RE = re.compile(r"(dead|dup\w*|duplicates?|untested|unbound)\D{0,12}(\d+)\s*(?:->|→)\s*(\d+)", re.I)
COMMIT_RE = re.compile(r"\b[0-9a-f]{7,12}\b")


def _now() -> float:
    return time.time()


def enabled() -> bool:
    try:
        with open(CONFIG, encoding="utf-8-sig") as fh:
            return (json.load(fh).get("fanout") or {}).get("enabled", True) is not False
    except (OSError, ValueError):
        return True


def load() -> dict:
    try:
        with open(LEDGER, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        doc = {}
    doc.setdefault("schema", "f1s-fanout/1")
    doc.setdefault("versions", {})
    doc.setdefault("queued", {})
    return doc


def save(doc: dict) -> None:
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, LEDGER)


def live_seats(days: float = LIVE_DAYS, projects: str = PROJECTS, now: float | None = None) -> list[str]:
    """Seats with a conversation transcript touched within `days` — the cwds whose tasks are running now."""
    cut = (now or _now()) - days * 86400
    out = set()
    for path in glob.glob(os.path.join(projects, "C--ai-workspace-*", "*.jsonl")):
        try:
            if os.path.getmtime(path) < cut:
                continue
        except OSError:
            continue
        name = os.path.basename(os.path.dirname(path))[len("C--ai-workspace-"):]
        seat = name.replace("-", "_")
        if EXCLUDE.match(seat) or not os.path.isdir(os.path.join(HUB, seat)):
            continue
        out.add(seat)
    return sorted(out)


SCAN_EXT = (".py", ".mjs", ".js", ".ts", ".tsx", ".ps1", ".cmd", ".bat", ".toml", ".yaml", ".yml")
SCAN_SKIP = {"node_modules", "runtime", "venv", "__pycache__", "_delete", "dist", "build", "models", "data", "evidence"}
SCAN_BUDGET_S = 6.0
SCAN_MAX_FILES = 6000


def tokens(files) -> list[str]:
    """Names a seat's code would have to mention for a changed hub engine to touch it: the stem of each changed .py
    (tests left out), in both spellings (`f1s-sources` / `f1s_sources`).  Short stems are dropped: they match by chance."""
    out = set()
    for f in files or []:
        base = os.path.basename(str(f).replace("\\", "/"))
        stem, ext = os.path.splitext(base)
        if ext.lower() != ".py" or stem.startswith("test_") or len(stem) < 6:
            continue
        out.update({stem, stem.replace("-", "_")})
    return sorted(out)


def relevance(seat: str, files, root: str | None = None, budget_s: float = SCAN_BUDGET_S) -> dict:
    """Does this seat's own code name any engine the ship changed?  Measured 2026-11-11: of 210 self-review orders at
    least 54 came back "no finding possible", each one a paid wake that the seat answered with this same grep; four
    seats spent 50-61 % of their tokens on wakes.  No tokens (nothing to look for), a missing tree or a scan that runs
    out of budget all answer `relevant` - the order goes out as before."""
    toks = tokens(files)
    base = root or os.path.join(HUB, seat)
    if not toks or not os.path.isdir(base):
        return {"relevant": True, "why": "no engine named by the ship" if not toks else "no tree", "hits": []}
    rx = re.compile("|".join(re.escape(t) for t in toks))
    t0, seen, hits = time.time(), 0, []
    for cur, dirs, names in os.walk(base):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SCAN_SKIP]
        for name in names:
            if not name.lower().endswith(SCAN_EXT):
                continue
            seen += 1
            if seen > SCAN_MAX_FILES or time.time() - t0 > budget_s:
                return {"relevant": True, "why": "scan ran out of budget", "hits": hits}
            path = os.path.join(cur, name)
            try:
                if os.path.getsize(path) > 1_000_000:
                    continue
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    for i, line in enumerate(fh, 1):
                        if rx.search(line):
                            hits.append(f"{os.path.relpath(path, base).replace(os.sep, '/')}:{i}")
                            break
            except OSError:
                continue
            if len(hits) >= 5:
                return {"relevant": True, "why": "names a changed engine", "hits": hits}
    return {"relevant": bool(hits), "hits": hits, "files": seen,
            "why": "names a changed engine" if hits else f"none of {', '.join(toks)} in {seen} code files"}


def changed_engines(since: float, hub: str | None = None) -> list[str] | None:
    """Hub engines committed since `since` (the previous ship), read from git.  ship-f1s passes `--files` only for
    paths it commits itself; 1.45.444 (2026-11-30) was shipped after its engines were already committed, the list came
    in empty, `relevance` answered "no engine named by the ship" and all 20 seats were woken for a change that 8 of them
    answered "no finding possible".  None = git could not answer (the order goes out as before); [] = no engine changed."""
    import subprocess
    try:
        proc = subprocess.run(["git", "log", f"--since=@{int(since)}", "--name-only", "--pretty=format:", "--",
                               "_skill/engines"], cwd=hub or HUB, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return sorted({ln.strip() for ln in proc.stdout.splitlines() if ln.strip().endswith(".py")})


def order_text(versions: list[str], why: str, verified_by: str, seat: str, hits=None) -> str:
    v = ", ".join(versions)
    return "\n".join(([f"YOUR TREE NAMES THE CHANGED ENGINE AT: {', '.join(hits[:5])} - start there."] if hits else []) + [
        f"F1S {v} shipped from the curator seat. What changed: {why}",
        f"Verified on the hub by: {verified_by}",
        "OUTCOME (yours to reach, in your own cwd only; the steps are your call): the class of problem this change "
        "addressed does not exist in your tree or in your current task, and your tests are green.",
        f"VERIFIER: `python C:/ai_workspace/_skill/engines/f1s_prune.py scan --cwd C:/ai_workspace/{seat}` (dead functions, "
        "duplicate bodies, untested modules) plus your own test command; `_lean/fames/f1s_audit.py` if it covers the rule.",
        "NO POSSIBLE FINDING: if the change cannot touch your cwd (it names files or rules you do not have), answer in one "
        "line `--note \"no finding possible: <why>\"` and stop; do not scan to prove a negative.",
        "LIMITS: a red test reverts that change. Do not touch shared fleet skills (junctions to _skill/fleet-skills), other "
        "cwds, quant/fracdigi, or anything an open order froze. No new .md/.json.",
        "ANSWER: before -> after counts per checker (e.g. `dead 15 -> 3, duplicates 29 -> 13`), the commit hash, the one "
        "green test command, and what you left with its reason; evidence paths only.",
    ])


def gap_s() -> float:
    try:
        with open(CONFIG, encoding="utf-8-sig") as fh:
            return float((json.load(fh).get("fanout") or {}).get("gap_h", GAP_S / 3600)) * 3600
    except (OSError, ValueError, TypeError):
        return GAP_S


def _last_issued(doc: dict, seat: str) -> float:
    return max((float((r["orders"].get(seat) or {}).get("issued_at") or 0) for r in doc["versions"].values()
                if (r["orders"].get(seat) or {}).get("n")), default=0.0)


def _issue(doc: dict, seat: str, versions: list[str], now: float, hits=None) -> int:
    """One order carrying every version in `versions`; it is recorded under the newest one."""
    import curator_orders
    recs = [doc["versions"][v] for v in versions if v in doc["versions"]]
    why = recs[-1].get("why", "") if len(recs) == 1 else " | ".join(f"{v}: {doc['versions'][v].get('why', '')}"
                                                                    for v in versions if v in doc["versions"])
    o = curator_orders.issue(seat, TITLE.format(version=versions[-1]),
                             order_text(versions, why, recs[-1].get("verified_by", ""), seat, hits=hits),
                             cwd=CURATOR_CWD, routine=True, ledger=True)
    recs[-1]["orders"][seat] = {"n": o["n"], "state": "open", "issued_at": now, "versions": versions}
    return o["n"]


def _scan(seat: str) -> dict:
    import f1s_prune
    return f1s_prune.scan_cwd(os.path.join(HUB, seat), with_ruff=False)["code"]


def sweep_unclaimed(doc: dict, now: float, scan=None) -> dict:
    """A self-review no conversation claimed, answered or was sent (the seat has no open chat) is settled by the order's own
    verifier, run here at zero model cost, and closed; seven such orders sat open for the curator to chase (2026-11-11)."""
    import curator_orders
    out = {}
    for rec in doc["versions"].values():
        for seat, row in rec["orders"].items():
            if len(out) >= SWEEP_PER_COLLECT:
                return out
            if row.get("state") != "open" or not row.get("n") or now - float(row.get("issued_at") or 0) < UNCLAIMED_S:
                continue
            try:
                order = curator_orders._find(curator_orders.load(seat), row["n"])
                if order.get("status") != "open" or order.get("answer") or order.get("owner") or order.get("delivery"):
                    continue
                code = (scan or _scan)(seat)
                counts = {k: [int(code.get(k, 0))] * 2 for k in ("dead", "duplicates", "untested")}
                note = (f"measured by the curator, no conversation took it in {int(UNCLAIMED_S / 3600)} h: "
                        + ", ".join(f"{k} {v[0]}" for k, v in counts.items()) + "; nothing changed in the seat")
                curator_orders.close(seat, row["n"], cwd=CURATOR_CWD, note=note)
                row.update(state="measured", answered_at=now, counts=counts, reason=note)
                out[seat] = row["n"]
            except Exception:  # noqa: BLE001 - one seat failing must not stop the collect
                continue
    return out


def flush(doc: dict, now: float) -> dict:
    """Issue what queued behind an open review or the gap, once neither holds (before this a queued version waited for the
    next ship, and the last one of a day never went out)."""
    import curator_orders
    out = {}
    for seat in sorted(doc["queued"]):
        versions = [v for v in doc["queued"][seat] if v in doc["versions"]]
        try:
            if not versions:
                doc["queued"].pop(seat)
                continue
            if now - _last_issued(doc, seat) < gap_s():
                continue
            if any(TITLE_RE.match(o.get("title") or "") for o in curator_orders.open_orders(seat)):
                continue
            out[seat] = _issue(doc, seat, versions, now)
            doc["queued"].pop(seat)
        except Exception:  # noqa: BLE001 - one seat failing must not stop the collect
            continue
    return out


def ship(version: str, why: str, verified_by: str, now: float | None = None, files=None, relevant=None,
         changed=None) -> dict:
    """Called by ship-f1s after the hub commit is on origin: one self-review order per live seat whose own code names a
    changed engine (`files`); a seat that names none is recorded `not_applicable` with the measurement and is not woken."""
    if not enabled():
        return {"skipped": "fanout disabled"}
    now = now or _now()
    import curator_orders
    doc = load()
    rec = doc["versions"].setdefault(version, {"why": why, "verified_by": verified_by, "shipped_at": now, "orders": {}})
    issued, queued, skipped = {}, {}, {}
    no_engine = False
    if not files and relevant is None:
        prev = max([float(r.get("shipped_at") or 0) for v, r in doc["versions"].items() if v != version] or [0.0])
        derived = (changed or changed_engines)(prev) if prev else None
        if derived is not None:
            files, no_engine = derived, not tokens(derived)
    rec["files"] = list(files or [])
    for seat in live_seats(now=now):
        try:
            had = rec["orders"].get(seat) or {}
            if had.get("n") or had.get("state") == "not_applicable" or version in doc["queued"].get(seat, []):
                continue        # the same version shipped twice (a re-run ship-f1s): this seat already has it
            rel = ({"relevant": False, "why": "the ship changed no hub engine since the previous ship"} if no_engine
                   else (relevant or relevance)(seat, files))
            if not rel.get("relevant"):
                rec["orders"][seat] = {"n": None, "state": "not_applicable", "issued_at": now, "reason": rel.get("why", "")}
                skipped[seat] = rel.get("why", "")
                continue
            open_review = [o for o in curator_orders.open_orders(seat) if TITLE_RE.match(o.get("title") or "")]
            if open_review:
                doc["queued"].setdefault(seat, [])
                if version not in doc["queued"][seat]:
                    doc["queued"][seat].append(version)
                queued[seat] = open_review[0]["n"]
                continue
            if now - _last_issued(doc, seat) < gap_s():
                doc["queued"].setdefault(seat, []).append(version)
                queued[seat] = 0        # nothing open: it waits for the gap, and collect() issues it
                continue
            issued[seat] = _issue(doc, seat, [*(doc["queued"].pop(seat, []) or []), version], now, hits=rel.get("hits"))
        except Exception as exc:  # noqa: BLE001 - one seat failing must not stop the ship
            rec["orders"][seat] = {"n": None, "state": f"error {type(exc).__name__}", "issued_at": now}
    save(doc)
    return {"version": version, "issued": issued, "queued": queued, "not_applicable": skipped}


def _counts(text: str) -> dict:
    out = {}
    for m in COUNT_RE.finditer(text or ""):
        key = m.group(1).lower()
        key = "duplicates" if key.startswith("dup") else key
        out[key] = [int(m.group(2)), int(m.group(3))]
    return out


def collect(now: float | None = None) -> dict:
    """Read every self-review order's state back from the seats' order files into the ledger."""
    now = now or _now()
    import curator_orders
    doc = load()
    for version, rec in doc["versions"].items():
        for seat, row in rec["orders"].items():
            if not row.get("n") or row.get("state") in ("done", "cannot", "closed", "measured"):
                continue
            try:
                order = curator_orders._find(curator_orders.load(seat), row["n"])
            except Exception:  # noqa: BLE001
                continue
            ans = order.get("answer") or {}
            status = order.get("status") or "open"
            if ans:
                reason = ans.get("reason") or ""
                kind = "done" if ans.get("evidence") else "cannot"     # a mechanically closed order keeps what the seat said
                row.update(state=kind if status in ("done", "cannot", "closed") else "answered", answered_at=ans.get("at"),
                           counts=_counts(reason), commits=COMMIT_RE.findall(reason)[:3], evidence=ans.get("evidence") or [],
                           reason=reason[:600])
            elif status == "closed":
                row["state"] = "closed"
        answered = sum(1 for r in rec["orders"].values() if r.get("state") not in ("open", None) and r.get("n"))
        total = sum(1 for r in rec["orders"].values() if r.get("n"))
        rec["answered"], rec["total"] = answered, total
        if total and (answered == total or now - float(rec.get("shipped_at") or 0) > REPORT_AFTER_S) and not rec.get("report_due"):
            rec["report_due"] = now
    if enabled():
        sweep_unclaimed(doc, now)
        flush(doc, now)
    save(doc)
    return doc


def report(version: str | None = None) -> str:
    doc = load()
    if not doc["versions"]:
        return "f1s_fanout: nothing shipped through the fan-out yet"
    version = version or sorted(doc["versions"], key=lambda v: [int(x) for x in v.split(".")])[-1]
    rec = doc["versions"].get(version)
    if not rec:
        return f"f1s_fanout: no fan-out for {version}"
    lines = [f"F1S {version} fan-out — {rec.get('answered', 0)}/{rec.get('total', 0)} seats answered; change: {rec.get('why', '')[:160]}"]
    for seat, row in sorted(rec["orders"].items()):
        c = row.get("counts") or {}
        cs = ", ".join(f"{k} {a}->{b}" for k, (a, b) in c.items()) or "-"
        lines.append(f"  {seat:14} #{row.get('n')} {row.get('state', 'open'):9} {cs}; commit {','.join(row.get('commits') or []) or '-'}"
                     + (f"; {row['reason'][:140]}" if row.get("state") in ("cannot", "measured") and row.get("reason") else ""))
    return "\n".join(lines)


def curator_line(now: float | None = None) -> str:
    """One line for curator_orders.injection(): a completed (or 12 h old) fan-out that the curator has not reported yet."""
    now = now or _now()
    doc = load()
    due = [v for v, r in doc["versions"].items() if r.get("report_due") and not r.get("reported_at")]
    if not due:
        return ""
    v = sorted(due, key=lambda s: [int(x) for x in s.split(".")])[-1]
    r = doc["versions"][v]
    return (f"F1S FAN-OUT {v}: {r.get('answered', 0)}/{r.get('total', 0)} seats answered their self-review — "
            f"run `python _skill/engines/f1s_fanout.py report {v}`, put the table in the reply, then `f1s_fanout.py reported {v}`.")


def mark_reported(version: str, now: float | None = None) -> None:
    doc = load()
    if version in doc["versions"]:
        doc["versions"][version]["reported_at"] = now or _now()
        save(doc)


def status() -> dict:
    doc = load()
    return {v: {"answered": r.get("answered", 0), "total": r.get("total", 0), "report_due": bool(r.get("report_due")),
                "reported": bool(r.get("reported_at"))} for v, r in doc["versions"].items()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("ship")
    s.add_argument("version")
    s.add_argument("--why", required=True)
    s.add_argument("--verified-by", required=True)
    sub.add_parser("collect")
    r = sub.add_parser("report")
    r.add_argument("version", nargs="?")
    m = sub.add_parser("reported")
    m.add_argument("version")
    sub.add_parser("status")
    sub.add_parser("live")
    a = ap.parse_args(argv)
    if a.cmd == "ship":
        print(json.dumps(ship(a.version, a.why, a.verified_by), ensure_ascii=False))
    elif a.cmd == "collect":
        collect()
        print(json.dumps(status(), ensure_ascii=False))
    elif a.cmd == "report":
        collect()
        print(report(a.version))
    elif a.cmd == "reported":
        mark_reported(a.version)
        print("ok")
    elif a.cmd == "status":
        print(json.dumps(status(), ensure_ascii=False, indent=1))
    elif a.cmd == "live":
        print(json.dumps(live_seats()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
