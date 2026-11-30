#!/usr/bin/env python3
r"""inbox.py — agent-to-agent INBOX: the visualize / operate / deliver layer over _bus.

The A2A bus (_bus.py) ALREADY stores per-recipient messages at _bus\inbox\<agent>\*.json
(kinds: note / question / reply / directive). This engine adds the inbox EXPERIENCE on top,
WITHOUT modifying _bus (which every SessionStart hook calls — keep its blast radius zero):

  send   — author a rich (multi-line markdown) message INTO another agent's inbox, so a
           handoff that used to be "master writes a prompt -> operator copy-pastes into the
           target session" becomes ONE 0-token call the recipient auto-eats next session.
  pickup — full-body render of an agent's ACTIONABLE inbox (kind in task/directive/question);
           the agent runs this as its first step (pointed to by a short directive the existing
           hook already surfaces), eats the full body, executes, then acks. Lazy-load = no
           per-session context bloat (PPTT-clean), unlike injecting every body at start.
  portal — 0-token snapshot of EVERY agent's inbox -> _registry\inbox_portal.json, which the
           hub portal generator bakes into ai_master.html's "inbox" tab (per-agent, non-empty open).
  ack    — mark one / all messages handled (removes them; they stop re-surfacing).

Body convention: the _bus 'text' field carries the FULL markdown. First non-empty line = title
(shown collapsed); the rest = body (shown expanded / eaten on pickup). No _bus schema change.

  see _bus.py (the store) · 50-techniques\portal-one-click-action-server-security.md
  see 50-techniques\portal-data-model-embedded-vs-fetched.md (ai_master.html = embedded snapshot)
  KB 2026.06.09-18
"""
import os, sys, json, glob, re

ENG = os.path.join(os.environ.get("AI_WORKSPACE", r"C:\ai_workspace"), "_skill", "engines")
sys.path.insert(0, ENG)
import _bus  # co-located engine: the store + atomic primitives  # noqa: E402

HUB = os.environ.get("AI_WORKSPACE", r"C:\ai_workspace")
PORTAL_OUT = os.path.join(HUB, "_registry", "inbox_portal.json")
ACTIONABLE = ("task", "directive", "question")
JIRA_THREAD = re.compile(r"^JIRA-\d+$")  # jira tab owns these (filed as directive thread=JIRA-####)
KEEP_NOTES = 6                           # most-recent non-actionable notes/replies kept per agent
NOTE_MAX_AGE_DAYS = 7                    # expire_notes default: drop stale note/reply from disk


def _title(text):
    for ln in (text or "").splitlines():
        if ln.strip():
            return ln.strip()[:120]
    return "(empty)"


def _whoami(cwd):
    try:
        import _projects
        if _projects.get(cwd):           # arg is already a canonical project key (pickup ai_career)
            return cwd
        name, _ = _projects.whoami(cwd)  # else resolve a filesystem cwd -> project (pickup C:\...\ai_career)
        if name and name != "unknown":
            return name
    except Exception:
        pass
    try:
        from _local_curator import local_curator
        return local_curator()
    except Exception:
        pass
    return "ai_master"


def _cli_agent(argv_tail):
    """Resolve seat for bare pickup/ack from any cwd (PowerShell-safe)."""
    try:
        import _projects
    except ImportError:
        _projects = None
    if argv_tail and not argv_tail[0].startswith("-"):
        key = _whoami(argv_tail[0])
        if _projects and _projects.is_hub_seat(key):
            return key
    if _projects:
        name, _ = _projects.whoami(os.getcwd())
        if name and name != "unknown" and _projects.is_hub_seat(name):
            return name
    try:
        from _local_curator import local_curator
        return local_curator()
    except Exception:
        pass
    return "ai_master"


def send(to, frm, text, kind="task", thread=None):
    """One 0-token call replaces the prompt-copy-paste dance: drop a message in <to>'s inbox."""
    mid = _bus.send(to, frm, text, kind=kind, thread=thread)
    try:
        import extreme_confirm as _ec
        agent = _bus._canon_to(to)
        _ec.on_send(agent, mid, _bus._canon_to(frm), kind)
    except Exception:
        pass
    return mid


def _hubclock_ack_refusal(project, mid):
    """A HubClock DRIVE handoff may be acked only once its cause is gone (F1S 當下閉環 item 4): the rider's latest
    run is green, or for a pinned-drift handoff no pinned file still differs. Returns the refusal text or ''."""
    try:
        with open(os.path.join(_bus.INBOX, project, mid + ".json"), encoding="utf-8-sig") as fh:
            sender = str(json.load(fh).get("from") or "")
    except (OSError, ValueError):
        return ""
    if not sender.startswith("hubclock-") or sender == "hubclock-stall":
        return ""
    if sender == "hubclock-pinned-drift":
        try:
            import pinned_drift
            rows = pinned_drift.drifted()
        except Exception:  # noqa: BLE001
            return ""
        return ("refuse ack %s: pinned file(s) still differ from the shipped runtime: %s"
                % (mid, ", ".join(r["path"] for r in rows))) if rows else ""
    rider = sender[len("hubclock-"):]
    try:
        with open(os.path.join(os.path.dirname(_bus.RT), "_registry", "hubclock-rider-results.json"),
                  encoding="utf-8-sig") as fh:
            row = (json.load(fh).get("riders") or {}).get(rider) or {}
    except (OSError, ValueError):
        return ""
    if row and row.get("last_rc") != 0:
        return ("refuse ack %s: rider %s is still red (last rc %s at %s); fix it and let one run pass first"
                % (mid, rider, row.get("last_rc"), row.get("last_fired")))
    return ""


def ack(project, ids=None, by="agent"):
    """Mark handled: remove one/all of <project>'s messages so they stop re-surfacing."""
    ids_list = list(ids) if ids else None
    if ids_list:
        for mid in ids_list:
            reason = _hubclock_ack_refusal(project, mid)
            if reason:
                raise SystemExit(reason)
        try:
            import extreme_confirm as _ec
            for mid in ids_list:
                ok, reason = _ec.can_ack(project, mid, by=by)
                if not ok:
                    raise SystemExit(reason)
        except ImportError:
            pass
    _bus.inbox_clear(project, set(ids_list) if ids_list else None)
    try:
        import extreme_confirm as _ec
        if ids_list:
            _ec.on_ack(project, ids_list, by=by)
    except ImportError:
        pass


def _agent_inboxes():
    out = {}
    for d in sorted(glob.glob(os.path.join(_bus.INBOX, "*"))):
        if not os.path.isdir(d):
            continue
        agent = os.path.basename(d)
        msgs = _bus.inbox(agent)
        if msgs:
            out[agent] = msgs
    return out


def pickup(cwd, maxn=8, *, stamp_pickup=True):
    """Render actionable inbox; background renderers must disable the agent-read stamp."""
    key = _whoami(cwd)
    msgs = [m for m in _bus.inbox(key) if m.get("kind") in ACTIONABLE]
    if msgs and stamp_pickup:
        try:
            import extreme_confirm as _ec
            if _ec.is_pilot(key):
                _ec.on_pickup(key, [m.get("id") for m in msgs])
        except Exception:
            pass
    if not msgs:
        return ""
    head = (f"INBOX — {len(msgs)} item(s) addressed to {key} (auto-surfaced until you ack). Read each, "
            f"DO it, then ack:  python $env:AI_WORKSPACE\\_skill\\engines\\inbox.py ack {key} <id>")
    out = [head, ""]
    show = msgs if maxn is None or maxn <= 0 else msgs[-maxn:]
    for m in show:
        out.append("=== [%s] from %s · %s · id=%s%s ==="
                   % (m.get("kind", "?"), m.get("from", "?"), m.get("at", ""), m.get("id", ""),
                      (" · thread=" + m["thread"]) if m.get("thread") else ""))
        out.append((m.get("text") or "").rstrip())
        out.append("")
    return "\n".join(out)


def _parse_at(at):
    """Parse _bus 'at' timestamp -> epoch seconds, or None."""
    if not at:
        return None
    try:
        import time as _t
        return _t.mktime(_t.strptime(str(at).strip(), "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return None


def expire_notes(max_age_days=NOTE_MAX_AGE_DAYS, dry_run=False):
    """Globally remove stale note/reply messages from all agent inboxes.

    ACTIONABLE kinds (task/directive/question) are NEVER expired here — use ack/jira complete.
    Runs at portal bake and on demand:  python inbox.py expire-notes [--days N] [--dry-run]
    """
    import time as _t
    cutoff = _t.time() - int(max_age_days) * 86400
    removed = []
    for d in sorted(glob.glob(os.path.join(_bus.INBOX, "*"))):
        if not os.path.isdir(d):
            continue
        agent = os.path.basename(d)
        for p in glob.glob(os.path.join(d, "*.json")):
            m = _bus._load_json(p, {})
            kind = m.get("kind") or "note"
            if kind in ACTIONABLE:
                continue
            if kind not in ("note", "reply"):
                continue
            ts = _parse_at(m.get("at")) or os.path.getmtime(p)
            if ts >= cutoff:
                continue
            rec = {"agent": agent, "id": m.get("id"), "from": m.get("from"), "at": m.get("at"), "kind": kind}
            removed.append(rec)
            if not dry_run:
                _bus.archive_message(p, agent)
    if removed and not dry_run:
        _bus.rebuild_state()
    return removed


def fleet_summary():
    """0-token master view: per-agent inbox counts + pending questions (for ai_master.html bake)."""
    import _projects
    rows = []
    try:
        names = sorted(_projects._load().keys())
    except Exception:
        names = sorted(os.path.basename(d) for d in glob.glob(os.path.join(_bus.INBOX, "*")) if os.path.isdir(d))
    for name in names:
        msgs = _bus.inbox(name)
        qs = [m for m in msgs if m.get("kind") == "question"]
        todo = [m for m in msgs if m.get("kind") in ACTIONABLE]
        notes = [m for m in msgs if m.get("kind") not in ACTIONABLE]
        rows.append({
            "agent": name,
            "total": len(msgs),
            "actionable": len(todo),
            "questions": len(qs),
            "notes": len(notes),
            "latest_from": (todo[-1].get("from") if todo else (notes[-1].get("from") if notes else "")),
        })
    return {"generated": _bus._iso(), "agents": rows}


def portal():
    """0-token snapshot of all agent inboxes -> _registry\\inbox_portal.json (for the bake).

    Lifecycle (so the tab is a live dashboard, not an append-only dump):
      - expire_notes() runs first (global stale note/reply purge);
      - JIRA-#### threads are surfaced as directives into the owner's inbox, but the 'jira' tab
        already owns them -> excluded here (no double-display across two tabs);
      - ACTIONABLE items (task/directive/question) are NEVER dropped — that's the point of the tab;
      - stale non-actionable notes/replies are capped to the most-recent KEEP_NOTES per agent
        (full history always remains in _bus\\inbox until expire_notes).
    """
    expire_notes()
    data = {"generated": _bus._iso(), "agents": {}, "fleet": fleet_summary()}
    for agent, msgs in _agent_inboxes().items():
        msgs = [m for m in msgs if not JIRA_THREAD.match(str(m.get("thread") or ""))]
        notes = [m for m in msgs if m.get("kind") not in ACTIONABLE]
        keep = {id(m) for m in msgs if m.get("kind") in ACTIONABLE}
        keep |= {id(m) for m in notes[-KEEP_NOTES:]}
        items = []
        for m in msgs:
            if id(m) not in keep:
                continue
            txt = m.get("text") or ""
            body = txt if len(txt) <= 1500 else txt[:1500] + "\n…(截斷;全文見 _bus\\inbox)"
            items.append({
                "id": m.get("id"), "from": m.get("from"), "at": m.get("at"),
                "kind": m.get("kind", "note"), "thread": m.get("thread"),
                "actionable": m.get("kind") in ACTIONABLE,
                "title": _title(txt), "body": body,
            })
        if items:
            data["agents"][agent] = items
    os.makedirs(os.path.dirname(PORTAL_OUT), exist_ok=True)
    _bus._atomic_write(PORTAL_OUT, json.dumps(data, ensure_ascii=False, indent=2))
    try:
        import extreme_confirm as _ec
        _ec.refresh()
    except Exception:
        pass
    return data


if __name__ == "__main__":
    a = sys.argv[1:]
    if a and a[0] == "send" and len(a) >= 4:
        # send <to> <from> [--kind K] [--thread T] <text...|@bodyfile>
        to, frm, rest, kind, thread = a[1], a[2], a[3:], "task", None
        while rest and rest[0] in ("--kind", "--thread"):
            if rest[0] == "--kind":
                kind = rest[1]
            else:
                thread = rest[1]
            rest = rest[2:]
        text = " ".join(rest)
        if text.startswith("@"):  # @path -> read the (long, multi-line) markdown body from file
            text = open(text[1:], encoding="utf-8").read()
        # A shell heredoc can turn a Windows path's backslash-a into BEL; warn, never drop the message.
        ctrl = sorted({hex(ord(c)) for c in text if ord(c) < 32 and c not in "\n\r\t"})
        if ctrl:
            print("warning: control characters in body (backslash escape?):", " ".join(ctrl), file=sys.stderr)
        mid = send(to, frm, text, kind=kind, thread=thread)
        written = _bus._load_json(os.path.join(_bus.INBOX, _bus._canon_to(to), mid + ".json"), {})
        if written.get("id") != mid or written.get("text") != text:
            print("NOT sent: read-back of", mid, "did not match", file=sys.stderr)
            sys.exit(1)
        print("sent:", mid); _bus.rebuild_state()
    elif a and a[0] == "pickup":
        target = _cli_agent(a[1:])
        try:
            from ztm_fleet_inbox_debug import dbg
            dbg("A", "inbox.py:cli", "pickup", {"target": target, "cwd": os.getcwd(), "argc": len(a)})
        except ImportError:
            pass
        print(pickup(target))
    elif a and a[0] == "portal":
        d = portal()
        print("inbox_portal.json:", sum(len(v) for v in d["agents"].values()),
              "msg across", len(d["agents"]), "agent(s) ->", PORTAL_OUT)
    elif a and a[0] == "ack":
        by = "agent"
        rest = list(a[1:])
        if rest and rest[0] == "--by" and len(rest) > 1:
            by = rest[1]
            rest = rest[2:]
        try:
            import _projects
        except ImportError:
            _projects = None
        if rest and not rest[0].startswith("-"):
            candidate = rest[0]
            # Prefer explicit seat name when inbox dir exists — do NOT fall back to cwd
            # (systemic bug: ai_scar3 / stub seats were ack'd to wrong agent).
            inbox_dir = os.path.join(_bus.INBOX, candidate)
            if os.path.isdir(inbox_dir) or (
                _projects and (_projects.get(candidate) or _projects.is_hub_seat(candidate))
            ):
                project = candidate
            else:
                project = _cli_agent([candidate])
            ids = rest[1:] or None
        else:
            project = _cli_agent([])
            ids = rest or None
        ack(project, ids, by=by); _bus.rebuild_state()
        print("acked:", project, (ids or "(all)"), "by=%s" % by)
    elif a and a[0] == "list" and len(a) >= 2:
        for m in _bus.inbox(a[1]):
            print("  %s [%s] %s: %s" % (m.get("id"), m.get("kind"), m.get("from"), _title(m.get("text"))))
    elif a and a[0] in ("expire-notes", "expire_notes"):
        days = NOTE_MAX_AGE_DAYS
        dry = False
        rest = a[1:]
        while rest:
            if rest[0] in ("--days", "-d") and len(rest) > 1:
                days = int(rest[1]); rest = rest[2:]
            elif rest[0] == "--dry-run":
                dry = True; rest = rest[1:]
            else:
                break
        rm = expire_notes(days, dry_run=dry)
        print("expire_notes: %d removed (>%dd, dry_run=%s)" % (len(rm), days, dry))
        for r in rm[:20]:
            print("  - %(agent)s %(id)s [%(kind)s] from %(from)s @ %(at)s" % r)
        if len(rm) > 20:
            print("  ... +%d more" % (len(rm) - 20))
    elif a and a[0] == "fleet":
        import json as _json
        print(_json.dumps(fleet_summary(), ensure_ascii=False, indent=2))
    else:
        print(__doc__)
