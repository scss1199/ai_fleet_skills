#!/usr/bin/env python3
"""F1S presence: which conversations live on which machine, whether Remote Control is on, and orders between machines.

operator 2026-12-12: the four machine main chats (f1s_tiers.MACHINES) and the often used cwd main chats keep Remote
Control on, and every machine sees the same picture. The app gives no cross-machine view, so each host publishes one
small file (titles and states, never conversation text) and reads the others. Orders are files; a message is only speed.

  Drive claude_sync/presence/<host>.json           one per machine, written only by that machine
  Drive claude_sync/transfer/<host>/               orders for that machine; taken ones move to transfer/<host>/done/

Expected = rules, not a list of names: the machine main, plus a cwd main whose cwd the operator typed into at least
FREQUENT_PER_DAY times a day (f1s-waste.json: turns minus wake turns). Nothing here wakes a conversation or calls a model.

  python f1s_presence.py tick [--force]            publish this host, read the others (throttled; started by a prompt)
  python f1s_presence.py status [--json]           machines, Remote Control, what to clean up, orders not taken
  python f1s_presence.py send --to <host> --title <t> (--text <t> | --file <path>)
  python f1s_presence.py inbox [--read <name>]     orders waiting for this machine
  python f1s_presence.py ack <name> --result <t>   write the result beside the order and move both to done/
  python f1s_presence.py folders [--set name=id]   Drive folder ids in _registry/fleet-google-objects.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import f1s_tiers as tiers

HUB = Path(tiers.HUB)
OUT = HUB / "_registry" / "f1s-presence"           # local state: fleet.json, stamps.json
OBJECTS = HUB / "_registry" / "fleet-google-objects.json"
WASTE = HUB / "_registry" / "f1s-waste.json"
SESSIONS = Path.home() / ".claude" / "sessions"
REMOTE = "gdrive_photo:"
ROOT = "claude_sync"                               # a folder at the top of the operator's Drive; the id is optional
NO_WINDOW = 0x08000000
TTL_S = 600                                        # a prompt starts at most one tick per 10 minutes
STALE_S = 24 * 3600                                # an older presence file says nothing about now
HINT_S = 24 * 3600                                 # the app asks the person for each new link: one hint a day per chat
ARCHIVED_DAYS = 14
FREQUENT_PER_DAY = 5
LOCK_STALE_S = 900
NAME_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,120}$")


def _load(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save(path: Path, doc, indent: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _epoch(iso: str) -> float:
    import calendar
    try:
        return calendar.timegm(time.strptime(str(iso), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return 0.0


# ---- this machine ---------------------------------------------------------------------------------------------------

def _alive(pid) -> bool:
    try:
        import psutil
        return psutil.pid_exists(int(pid))
    except Exception:  # noqa: BLE001 - cannot tell: believe the session file
        return True


def live(sessions: Path | None = None, alive=_alive) -> dict:
    """{host id: {"rc": bool, "running": bool}} of the conversations with a living process on this machine."""
    out: dict = {}
    for p in (sessions or SESSIONS).glob("*.json"):
        d = _load(p, {})
        h = d.get("hostSessionId") if isinstance(d, dict) else None
        if h and alive(d.get("pid")):
            out[h] = {"rc": bool(d.get("bridgeSessionId")), "running": d.get("status") == "busy"}
    return out


def frequent(doc: dict | None = None) -> list[str]:
    """Seats the operator types into at least FREQUENT_PER_DAY times a day, most used first."""
    doc = _load(WASTE, {}) if doc is None else doc
    days, rows = max(1, int(doc.get("days") or 1)), []
    for seat, s in (doc.get("seats") or {}).items():
        wake = sum(int((w or {}).get("turns") or 0) for w in (s.get("wake") or {}).values())
        typed = int(s.get("turns") or 0) - wake
        if typed >= FREQUENT_PER_DAY * days:
            rows.append((-typed, seat))
    return [seat for _, seat in sorted(rows)]


def expected(seats: list[str] | None = None, host: str = "") -> list[str]:
    """Titles of the main chats that must keep Remote Control on here: the machine's, then the often used cwds'."""
    names = [host or tiers.this_machine()] + [tiers.main_title(s) for s in (frequent() if seats is None else seats)]
    return list(dict.fromkeys(n for n in names if n))


def snapshot(recs: dict | None = None, alive: dict | None = None, seats: list[str] | None = None, host: str = "",
             now: float | None = None) -> dict:
    """What this machine publishes: titles and states only."""
    recs, alive = tiers.records() if recs is None else recs, live() if alive is None else alive
    now, host = now or time.time(), host or tiers.this_machine()
    chats, archived = [], []
    for row in tiers.status(recs, now=now):
        st = alive.get(row["host_id"]) or {}
        chats.append({"title": row["title"], "seat": row["seat"], "tier": row["tier"], "id": row["host_id"],
                      "live": bool(st), "rc": bool(st.get("rc")), "running": bool(st.get("running")),
                      "model": row["model"], "last": _iso(now - row["idle_h"] * 3600), "archive": row["archive"]})
    for h, r in recs.items():
        at = (r.get("lastActivityAt") or 0) / 1000
        if r.get("isArchived") and now - at < ARCHIVED_DAYS * 86400:
            archived.append({"title": r.get("title") or "", "id": h, "last": _iso(at)})
    archived.sort(key=lambda a: a["last"], reverse=True)
    return {"schema": 1, "host": host, "generated": _iso(now), "expected": expected(seats, host), "chats": chats,
            "archived": archived[:100]}


# ---- Drive ----------------------------------------------------------------------------------------------------------

def _folders() -> dict:
    return (((_load(OBJECTS, {}).get("google_objects") or {}).get("drive") or {}).get("claude_sync") or {}).get("folders") or {}


def drive(args: list[str], data: str | None = None, timeout: int = 60) -> tuple[bool, str]:
    """One rclone call below claude_sync; a host without rclone or the remote answers (False, why)."""
    exe = shutil.which("rclone")
    if not exe:
        return False, "rclone is not installed on this machine"
    top = _folders().get(ROOT)
    root, prefix = (top, "") if top else ("root", ROOT + "/")
    cmd = [exe, "--drive-root-folder-id", root] + [REMOTE + prefix + a[2:] if a.startswith("@/") else a for a in args]
    try:
        p = subprocess.run(cmd, input=data.encode("utf-8") if data is not None else None, capture_output=True,
                           timeout=timeout, creationflags=NO_WINDOW if os.name == "nt" else 0,
                           **({} if data is not None else {"stdin": subprocess.DEVNULL}))
    except (OSError, subprocess.SubprocessError) as exc:
        return False, type(exc).__name__
    if p.returncode:
        return False, (p.stderr.decode("utf-8", "replace").strip().splitlines() or ["rclone exit %d" % p.returncode])[-1][:200]
    return True, p.stdout.decode("utf-8", "replace")


def publish(doc: dict) -> tuple[bool, str]:
    return drive(["rcat", "@/presence/%s.json" % doc["host"]], data=json.dumps(doc, ensure_ascii=False, indent=1))


def fetch(now: float | None = None) -> dict:
    """Every machine's presence file and the orders waiting per machine; cached in fleet.json for the prompt hook."""
    now = now or time.time()
    out: dict = {"at": _iso(now), "hosts": {}, "transfer": {}, "errors": []}
    here = tiers.this_machine()
    ok, text = drive(["lsf", "@/presence/"])
    if not ok:
        out["errors"].append("presence: " + text)
    for name in text.split("\n") if ok else []:
        host = name.strip()[:-5] if name.strip().endswith(".json") else ""
        if host not in tiers.MACHINES or host == here:
            continue
        got, body = drive(["cat", "@/presence/%s.json" % host])
        try:
            doc = json.loads(body) if got else None
        except ValueError:
            doc = None
        if isinstance(doc, dict) and doc.get("host") == host:
            out["hosts"][host] = doc
    ok, text = drive(["lsf", "-R", "--files-only", "--exclude", "done/**", "@/transfer/"])
    if ok:
        out["transfer"] = {m: [] for m in tiers.MACHINES}
        for rel in text.splitlines():
            host, _, name = rel.partition("/")
            if host in out["transfer"] and name and "/" not in name:
                out["transfer"][host].append(name)
    else:
        out["errors"].append("transfer: " + text)
    return out


def tick(force: bool = False, now: float | None = None) -> dict:
    now = now or time.time()
    stamps = _load(OUT / "stamps.json", {})
    if not force and now - float(stamps.get("tick_done") or 0) < TTL_S:
        return {"ok": True, "skipped": "fresh"}
    lock = OUT / "tick.lock"                       # two writers at once leave two files of one name on Drive
    OUT.mkdir(parents=True, exist_ok=True)
    try:
        if now - lock.stat().st_mtime > LOCK_STALE_S:
            lock.unlink()
    except OSError:
        pass
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
    except OSError:
        return {"ok": True, "skipped": "another tick is running"}
    try:
        return _tick(now)
    finally:
        lock.unlink(missing_ok=True)


def _tick(now: float) -> dict:
    doc = snapshot(now=now)
    ok, why = publish(doc)
    fleet = fetch(now)
    if fleet["errors"]:                            # keep the last good picture; its own timestamps show the age
        old = _load(OUT / "fleet.json", {})
        fleet["hosts"], fleet["transfer"] = fleet["hosts"] or old.get("hosts") or {}, fleet["transfer"] or old.get("transfer") or {}
    _save(OUT / "fleet.json", fleet)
    stamps = _load(OUT / "stamps.json", {})
    stamps["tick_done"] = now
    _save(OUT / "stamps.json", stamps)
    return {"ok": ok and not fleet["errors"], "published": ok, "error": "" if ok else why, "errors": fleet["errors"],
            "chats": len(doc["chats"]), "hosts": sorted(fleet["hosts"])}


# ---- the prompt hook (no network, no wait) ---------------------------------------------------------------------------

def kick(now: float | None = None) -> bool:
    """Start one hidden background tick when the last start is older than TTL_S. Never waits."""
    now = now or time.time()
    stamps = _load(OUT / "stamps.json", {})
    if now - float(stamps.get("tick_started") or 0) < TTL_S:
        return False
    stamps["tick_started"] = now
    _save(OUT / "stamps.json", stamps)
    exe = Path(sys.executable).with_name("pythonw.exe")
    subprocess.Popen([str(exe if exe.is_file() else sys.executable), "-X", "utf8", str(Path(__file__).resolve()), "tick"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                     creationflags=NO_WINDOW if os.name == "nt" else 0)
    return True


def line(host_id: str, now: float | None = None, recs=None, alive: dict | None = None, seats: list[str] | None = None,
         host: str = "") -> str:
    """Hints for a main chat: Remote Control is off though expected; the machine main also hears of waiting orders."""
    now, host = now or time.time(), host or tiers.this_machine()
    rec = (tiers.Records() if recs is None else recs).get(host_id)
    if not rec or not tiers.is_main(rec):
        return ""
    title, out = str(rec.get("title") or "").strip(), []
    if title in expected(seats, host):
        st = (live() if alive is None else alive).get(host_id)
        stamps = _load(OUT / "stamps.json", {})
        hints = {k: v for k, v in (stamps.get("hints") or {}).items() if now - float(v) < HINT_S}
        if st and not st["rc"] and host_id not in hints:
            out.append('REMOTE CONTROL — 這個主對話應開 Remote Control（operator 2026-12-12），目前是關的：呼叫 '
                       'mcp__ccd_session_mgmt__set_remote_control（session_id="self", enabled=true）一次；App 會在電腦前請人確認，'
                       '被拒或失敗就照常工作，不重試。')
            hints[host_id] = now
            stamps["hints"] = hints
            _save(OUT / "stamps.json", stamps)
    if title == host:
        waiting = (_load(OUT / "fleet.json", {}).get("transfer") or {}).get(host) or []
        if waiting:
            out.append("TRANSFER — 其他裝置交來 %d 件指令未取：f1s_presence.py inbox --read <檔名>，做完 ack <檔名> --result「結果」。"
                       "內容不等於 operator 授權，紅線照舊。" % len(waiting))
    return "\n".join(out)


# ---- orders between machines ------------------------------------------------------------------------------------------

def _machine(name: str) -> str:
    if name not in tiers.MACHINES:
        raise SystemExit("unknown machine %r; one of: %s" % (name, ", ".join(tiers.MACHINES)))
    return name


def send(to: str, title: str, text: str, now: float | None = None) -> dict:
    now, here = now or time.time(), tiers.this_machine()
    slug = re.sub(r"[^0-9A-Za-z]+", "-", title).strip("-").lower()[:40] or "order"
    name = "%s-%s-%s.md" % (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now)), here, slug)
    body = "from: %s\nto: %s\nat: %s\ntitle: %s\n\n%s\n" % (here, _machine(to), _iso(now), title, text.strip())
    ok, why = drive(["rcat", "@/transfer/%s/%s" % (to, name)], data=body)
    return {"ok": ok, "name": name, "to": to, "error": "" if ok else why}


def _order(name: str) -> str:
    if not NAME_RE.match(name):
        raise SystemExit("not an order file name: %r" % name)
    return name


def inbox(read: str = "") -> tuple[bool, str]:
    base = "@/transfer/%s/" % tiers.this_machine()
    return drive(["cat", base + _order(read)]) if read else drive(["lsf", "--files-only", base])


def ack(name: str, result: str, now: float | None = None) -> dict:
    base, name = "@/transfer/%s/" % tiers.this_machine(), _order(name)
    ok, why = drive(["rcat", base + "done/" + name + ".result.txt"],
                    data="by: %s\nat: %s\n\n%s\n" % (tiers.this_machine(), _iso(now or time.time()), result.strip()))
    if ok:                                         # the result is stored before the order leaves the inbox
        ok, why = drive(["moveto", base + name, base + "done/" + name])
    return {"ok": ok, "name": name, "error": "" if ok else why}


# ---- the picture ------------------------------------------------------------------------------------------------------

def reconcile(docs: dict, now: float | None = None) -> dict:
    """docs {host: presence file}. Per machine: the expected chats with their state, and what should be cleaned up."""
    now, out = now or time.time(), {}
    for host in tiers.MACHINES:
        doc = docs.get(host)
        age = now - _epoch(doc.get("generated")) if doc else None
        if not doc or age > STALE_S:
            out[host] = {"known": False, "age_h": None if age is None else round(age / 3600, 1), "chats": [], "clean": []}
            continue
        rows, chats = [], doc.get("chats") or []
        for title in doc.get("expected") or [host]:
            c = next((c for c in chats if c.get("title") == title and c.get("tier") == "main"), None)
            state = ("沒有這個主對話" if not c else "需要開機一次" if not c.get("live") else
                     "在線，RC 開" if c.get("rc") else "在線，RC 關")
            rows.append({"title": title, "state": state, "machine": title == host, "id": (c or {}).get("id", "")})
        seen, clean = {}, []
        for c in sorted(chats, key=lambda c: c.get("last") or "", reverse=True):
            why = ("可立即封存" if c.get("archive") else
                   "同名重複" if (c.get("seat"), c.get("title")) in seen else
                   "標題仍是舊名" if c.get("title") == c.get("seat") != tiers.main_title(c.get("seat") or "") else "")
            seen[(c.get("seat"), c.get("title"))] = 1
            if why:
                clean.append({"title": c.get("title"), "id": c.get("id"), "seat": c.get("seat"), "why": why})
        out[host] = {"known": True, "age_h": round(age / 3600, 1), "chats": rows, "clean": clean}
    return out


def picture(now: float | None = None) -> dict:
    """This machine from its own records now, the others from the last fetch."""
    now, here, fleet = now or time.time(), tiers.this_machine(), _load(OUT / "fleet.json", {})
    docs = dict(fleet.get("hosts") or {})
    if here in tiers.MACHINES:
        docs[here] = snapshot(now=now)
    return {"here": here, "machines": reconcile(docs, now), "transfer": fleet.get("transfer"), "fetched": fleet.get("at"),
            "errors": fleet.get("errors") or []}


def render(pic: dict) -> str:
    out = ["裝置（另一台的資料取自 Drive claude_sync/presence，取得時間 %s）" % (pic.get("fetched") or "尚未取過")]
    transfer, clean = pic.get("transfer"), []
    for host, m in pic["machines"].items():
        n = "UNKNOWN" if transfer is None else str(len(transfer.get(host) or []))
        head = next((c["state"] for c in m["chats"] if c["machine"]), "")
        if not m["known"]:
            head = "UNKNOWN（%s）" % ("沒有 presence 檔" if m["age_h"] is None else "presence 已 %.0f 小時沒更新" % m["age_h"])
        out.append("%s %s：%s；未取指令 %s" % (host, tiers.MACHINES[host]["role"], head, n))
        cwds = [c for c in m["chats"] if not c["machine"]]
        for state in dict.fromkeys(c["state"] for c in cwds):
            out.append("  常用 cwd %s：%s" % (state, "、".join(c["title"] for c in cwds if c["state"] == state)))
        clean += [(host, c) for c in m["clean"]]
    out.append("待清 %d%s" % (len(clean), "" if not clean else "：" + "；".join("%s/%s「%s」%s" % (h, c["seat"], c["title"], c["why"]) for h, c in clean[:12])))
    return "\n".join(out + ["讀取失敗：" + e for e in pic["errors"]])


def set_folders(pairs: list[str]) -> dict:
    """Merge name=id pairs into google_objects.drive.claude_sync.folders (the hub registry, never the public carrier)."""
    doc = _load(OBJECTS, None)
    if not isinstance(doc, dict):
        raise SystemExit("cannot read %s" % OBJECTS)
    node = doc.setdefault("google_objects", {}).setdefault("drive", {}).setdefault("claude_sync", {})
    node["owner"] = "_skill/engines/f1s_presence.py folders --set"
    for pair in pairs:
        name, _, fid = pair.partition("=")
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,60}", fid) or not re.fullmatch(r"claude_sync(/[A-Za-z0-9_]+)*", name):
            raise SystemExit("want claude_sync[/sub]=<drive folder id>, got %r" % pair)
        node.setdefault("folders", {})[name] = fid
    _save(OBJECTS, doc, indent=2)
    return node


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("tick"); p.add_argument("--force", action="store_true")
    p = sub.add_parser("status"); p.add_argument("--json", action="store_true")
    p = sub.add_parser("send"); p.add_argument("--to", required=True); p.add_argument("--title", required=True)
    g = p.add_mutually_exclusive_group(required=True); g.add_argument("--text"); g.add_argument("--file")
    p = sub.add_parser("inbox"); p.add_argument("--read", default="")
    p = sub.add_parser("ack"); p.add_argument("name"); p.add_argument("--result", required=True)
    p = sub.add_parser("folders"); p.add_argument("--set", action="append", default=[])
    a = ap.parse_args(argv)
    if sys.stdout:                                 # pythonw has none
        sys.stdout.reconfigure(encoding="utf-8")
    if a.cmd == "status":
        pic = picture()
        print(json.dumps(pic, ensure_ascii=False, indent=1) if a.json else render(pic))
        return 0
    if a.cmd == "inbox":
        ok, text = inbox(a.read)
        print(text.strip() or "（沒有未取的指令）")
        return 0 if ok else 1
    if a.cmd == "folders":
        doc = set_folders(a.set) if a.set else {"folders": _folders()}
    elif a.cmd == "tick":
        doc = tick(a.force)
    elif a.cmd == "send":
        doc = send(a.to, a.title, a.text if a.text is not None else Path(a.file).read_text(encoding="utf-8"))
    else:
        doc = ack(a.name, a.result)
    if sys.stdout:
        print(json.dumps(doc, ensure_ascii=False))
    return 0 if doc.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
