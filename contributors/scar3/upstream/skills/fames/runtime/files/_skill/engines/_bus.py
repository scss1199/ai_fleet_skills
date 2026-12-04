#!/usr/bin/env python3
"""_bus.py — the shared blackboard bus for INDEPENDENT, concurrent conversations.

THE MECHANISM (stateless sessions + one stateful disk store):
  - No conversation holds authoritative state in its context. The hub filesystem IS
    the single source of truth. Sessions are stateless workers that read it lazily and
    write to their OWN partition -> they never depend on each other -> fully independent.
  - Coordination without collision: per-owner write partitions + atomic tmp->rename +
    an append-only event log (total order) + a monotonic KB version (freshness).
  - Dynamic update at 0 token: sessions PULL the latest at natural checkpoints (session
    start, before a task) via tiny script reads / a 1-line STATE.md — never by loading
    everything, never by interrupting another session (independent sessions can't push).

API (all 0 Claude tokens — scripts read/write disk):
  register(sid, project) / heartbeat(sid) / active(maxage_min)
  log(actor, action, detail) / recent(n)
  send(to_project, frm, text) / inbox(project) / inbox_clear(project, ids)
  rebuild_state() -> writes STATE.md snapshot (surfaced by the SessionStart hook)
"""
import os,sys,json,time,glob,tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import BUS as RT, STATE, TECHNIQUE_OUTPUT  # %AI_WORKSPACE%\_bus (default C:\ai_workspace)
EVENTS=os.path.join(RT,"events.jsonl")
SESSIONS=os.path.join(RT,"sessions.json")
INBOX=os.path.join(RT,"inbox")
os.makedirs(RT,exist_ok=True); os.makedirs(INBOX,exist_ok=True)

def _now(): return int(time.time())
def _iso(t=None):
    return time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(t or time.time()))

def _atomic_write(path,text):
    d=os.path.dirname(path); fd,tmp=tempfile.mkstemp(dir=d)
    with os.fdopen(fd,"w",encoding="utf-8") as f: f.write(text)
    os.replace(tmp,path)

def _load_json(path,default):
    try: return json.loads(open(path,encoding="utf-8-sig").read())
    except Exception: return default

def log(actor,action,detail=""):
    """Append one event to the total-ordered log (atomic line append)."""
    rec={"ts":_now(),"at":_iso(),"actor":actor,"action":action,"detail":detail}
    with open(EVENTS,"a",encoding="utf-8") as f: f.write(json.dumps(rec,ensure_ascii=False)+"\n")
    return rec

def recent(n=15):
    if not os.path.exists(EVENTS): return []
    lines=open(EVENTS,encoding="utf-8-sig").read().splitlines()[-n:]
    out=[]
    for l in lines:
        try: out.append(json.loads(l))
        except Exception: pass
    return out

def register(sid, project, cwd=None):
    s = _load_json(SESSIONS, {})
    row = {"project": project, "started": _now(), "beat": _now()}
    if cwd:
        row["cwd"] = os.path.normpath(str(cwd))
    s[sid] = row
    _atomic_write(SESSIONS, json.dumps(s, ensure_ascii=False, indent=1))
    log(project, "session-start", sid[:12])
    return True

def register_cwd(sid,cwd):
    """Register resolving the project from the working dir via the matrix (robust naming)."""
    key="unknown"
    try:
        import _projects; key,_=_projects.whoami(cwd)
    except Exception:
        key=(os.path.basename(str(cwd).rstrip("\\/")) or "unknown")
    return register(sid, key, cwd=cwd)

def heartbeat(sid):
    s=_load_json(SESSIONS,{})
    if sid in s: s[sid]["beat"]=_now(); _atomic_write(SESSIONS,json.dumps(s,ensure_ascii=False,indent=1))

def active(maxage_min=30):
    s=_load_json(SESSIONS,{}); now=_now()
    return {k:v for k,v in s.items() if now-v.get("beat",0) < maxage_min*60}

def _canon_to(name):
    """Map legacy claude_* / short aliases -> canonical ai_* project keys."""
    _ALIAS = {"claude_technique": "ai_master", "technique": "ai_master", "hub": "ai_master", "master": "ai_master",
              "fracdigi_new_messages": "fracdigi", "fracdigi_meetings": "fracdigi",
              "fracdigi_insights": "fracdigi", "fracdigi_messages": "fracdigi"}
    if name in _ALIAS:
        return _ALIAS[name]
    try:
        import _projects
        m = _projects._load()
        if name in m:
            return name
        if name.startswith("claude_"):
            ai = "ai_" + name[len("claude_"):]
            if ai in m:
                return ai
        if ("ai_" + name) in m:
            return "ai_" + name
        if ("claude_" + name) in m:
            ai = "ai_" + name
            return ai if ai in m else "claude_" + name
    except Exception:
        pass
    return name

def send(to_project,frm,text,kind="note",thread=None):
    """Mailbox handoff: A drops a note for project B; B's next session reads it. Atomic."""
    to_project=_canon_to(to_project)
    d=os.path.join(INBOX,to_project); os.makedirs(d,exist_ok=True)
    # 2026-10-23: the id is second-resolution, so two same-second sends from one seat+kind shared a file name and
    # os.replace silently dropped the first. Claim the name with os.link (fails if it exists) and suffix -2, -3...
    base=f"{_now()}-{frm}-{kind[0]}"
    fd,tmp=tempfile.mkstemp(dir=d)
    with os.fdopen(fd,"w",encoding="utf-8") as f: f.write("")
    try:
        for n in range(1,1000):
            mid=base if n==1 else f"{base}-{n}"
            rec={"id":mid,"from":frm,"at":_iso(),"text":text,"kind":kind}
            if thread: rec["thread"]=thread
            with open(tmp,"w",encoding="utf-8") as f: f.write(json.dumps(rec,ensure_ascii=False))
            try:
                os.link(tmp,os.path.join(d,mid+".json")); break
            except FileExistsError:
                continue
        else:
            raise RuntimeError(f"_bus.send: no free id under {base}")
    finally:
        try: os.unlink(tmp)
        except OSError: pass
    log(frm,kind,f"-> {to_project}: {text[:60]}"); return mid

# ---- Agent-to-agent (A2A) discussion: async, turn-based Q/A over the bus ----
# Independent sessions can't talk in real time; this is an email-style thread. Agent A
# ask()s a question into B's inbox; B answers on its next turn via reply(); A reads the
# answer in its inbox. A thread log accumulates the exchange. ZT discipline: only read
# your pending questions (small) and answer concisely — don't poll whole boards.
THREADS=os.path.join(RT,"threads")

def _thread_append(thread,frm,role,text):
    os.makedirs(THREADS,exist_ok=True)
    with open(os.path.join(THREADS,thread+".jsonl"),"a",encoding="utf-8") as f:
        f.write(json.dumps({"at":_iso(),"from":frm,"role":role,"text":text},ensure_ascii=False)+"\n")

def ask(to_project,frm,text,thread=None):
    """A asks B a question (back-and-forth knowledge exchange). Returns the thread id."""
    thread=thread or f"{_now()}-{frm}-{to_project}"
    send(to_project,frm,text,kind="question",thread=thread)
    _thread_append(thread,frm,"Q",text); return thread

def reply(asker_project,frm,text,thread):
    """B answers A's question; the answer lands in A's inbox and the thread log."""
    send(asker_project,frm,text,kind="reply",thread=thread)
    _thread_append(thread,frm,"A",text); return thread

def pending_questions(project):
    """Questions in MY inbox awaiting my answer (what other agents asked me)."""
    return [m for m in inbox(project) if m.get("kind")=="question"]

def thread_log(thread):
    p=os.path.join(THREADS,thread+".jsonl")
    if not os.path.exists(p): return []
    return [json.loads(l) for l in open(p,encoding="utf-8-sig") if l.strip()]

def inbox(project):
    d=os.path.join(INBOX,project)
    return [_load_json(p,{}) for p in sorted(glob.glob(os.path.join(d,"*.json")))]

def archive_message(path,project):
    """Move a handled message out of the inbox into _delete/<date>-inbox/<project>/ (+ MANIFEST.jsonl line).

    Acking used to os.remove() the file, a permanent delete that only the operator may do (F1S 當下閉環 item 4,
    2026-10-18). The file leaving the inbox is still what "acked" means to every reader. Returns the new path,
    or None when the move failed (the message then stays in the inbox, unacked, rather than being deleted)."""
    import hashlib,shutil
    day=time.strftime("%Y-%m-%d")
    dest_dir=os.path.join(os.path.dirname(RT),"_delete",day+"-inbox",project)
    try:
        os.makedirs(dest_dir,exist_ok=True)
        data=open(path,"rb").read()
        dest=os.path.join(dest_dir,os.path.basename(path))
        if os.path.exists(dest): dest=dest[:-5]+"-%d.json"%_now()
        shutil.move(path,dest)
        with open(os.path.join(dest_dir,"MANIFEST.jsonl"),"a",encoding="utf-8") as fh:
            fh.write(json.dumps({"id":os.path.basename(path)[:-5],"project":project,"moved_at":_iso(),
                                 "sha256":hashlib.sha256(data).hexdigest(),"to":dest},ensure_ascii=False)+"\n")
        return dest
    except OSError as e:
        sys.stderr.write("_bus archive_message failed for %s: %s\n"%(path,e))
        return None

def inbox_clear(project,ids=None):
    d=os.path.join(INBOX,project)
    for p in glob.glob(os.path.join(d,"*.json")):
        if ids is None or os.path.basename(p)[:-5] in ids: archive_message(p,project)

def brief(cwd, maxn=6, width=220):
    """0-token auto-surface for the SessionStart hook. Surfaces TWO things so an agent
    actually processes its inbox on open, not just its directives:
      1. STANDING directives (kind=='directive') — re-shown every session until acted on
         (they do NOT auto-clear), so a hub broadcast propagates to all sessions.
      2. A one-line count + pickup pointer for ACTIONABLE mail (kind in task/question) —
         the lazy-load handle so the agent reads the full bodies and does them, then acks.
    Returns '' only when there is nothing directive AND nothing actionable."""
    key="unknown"
    try:
        import _projects; key,_=_projects.whoami(cwd)
    except Exception:
        key=(os.path.basename(str(cwd).rstrip("\\/")) or "unknown")
    msgs=inbox(key)
    ds=[m for m in msgs if m.get("kind")=="directive"]
    todo=[m for m in msgs if m.get("kind") in ("task","question")]
    if not ds and not todo: return ""
    out=[]
    if ds:
        out.append("STANDING DIRECTIVES for %s (%d) — re-surfaced every session until you act:" % (key,len(ds)))
        for m in ds[-maxn:]:
            t=" ".join((m.get("text") or "").split())
            if len(t)>width: t=t[:width-1]+"…"
            out.append("- [%s] %s" % (m.get("from","?"), t))
    if todo:
        kc={}
        for m in todo: kc[m.get("kind")]=kc.get(m.get("kind"),0)+1
        summ=", ".join("%d %s"%(v,k) for k,v in sorted(kc.items()))
        out.append("INBOX: %d actionable item(s) (%s) addressed to %s — read each full body, DO it, then ack:" % (len(todo),summ,key))
        hub = os.environ.get("AI_WORKSPACE") or os.environ.get("CLAUDE_COMMON") or r"C:\ai_workspace"
        out.append("  python %s\\_skill\\engines\\inbox.py pickup %s     (then: inbox.py ack %s <id>)" % (hub, key, key))
    elif ds:
        hub = os.environ.get("AI_WORKSPACE") or os.environ.get("CLAUDE_COMMON") or r"C:\ai_workspace"
        out.append("(ack & stop re-surfacing: python %s\\_skill\\engines\\inbox.py ack %s <id>)" % (hub, key))
    return "\n".join(out)

def rebuild_state():
    """Write the 0-token shared snapshot every session reads at start."""
    ver="?"
    try: ver=_load_json(os.path.join(TECHNIQUE_OUTPUT,"VERSION.json"),{}).get("kb_version","?")
    except Exception: pass
    act=active(); ev=recent(8)
    lines=[f"> SUMMARY: KB {ver} | {len(act)} active session(s) | {len(recent(9999))} events",
           "",f"# Shared STATE  (updated {_iso()})","",
           f"KB version: **{ver}**","","## Active sessions (heartbeat <30min)"]
    if act:
        for sid,v in act.items(): lines.append(f"- {v['project']} ({sid[:12]}) since {_iso(v['started'])}")
    else: lines.append("- (none)")
    lines+=["","## Recent events"]
    for e in reversed(ev): lines.append(f"- {e['at']} [{e['actor']}] {e['action']} {e['detail']}")
    # pending inboxes
    pend=[]
    for d in glob.glob(os.path.join(INBOX,"*")):
        n=len(glob.glob(os.path.join(d,"*.json")))
        if n: pend.append(f"{os.path.basename(d)}({n})")
    lines+=["","## Pending cross-session inbox","- "+(", ".join(pend) if pend else "(empty)")]
    _atomic_write(STATE,"\n".join(lines)+"\n"); return STATE

if __name__=="__main__":
    import sys
    a=sys.argv[1:]
    if a and a[0]=="register" and len(a)>=3:
        register(a[1],a[2]); rebuild_state()   # explicit project name
    elif a and a[0]=="register-cwd" and len(a)>=3:
        register_cwd(a[1],a[2]); rebuild_state()  # resolve project from cwd via matrix (hook uses this)
    elif a and a[0]=="state": rebuild_state(); print(open(STATE,encoding="utf-8-sig").read())
    elif a and a[0]=="brief" and len(a)>=2: print(brief(a[1]))   # hook: surface this project's standing directives
    elif a and a[0]=="inbox" and len(a)>=2:
        msgs=inbox(a[1])
        print(f"inbox[{a[1]}]: {len(msgs)} message(s)")
        for m in msgs: print(f"  [{m.get('from')}] {m.get('at')}: {m.get('text')}")
    elif a and a[0]=="send" and len(a)>=4:
        print("sent:",send(a[1],a[2]," ".join(a[3:]))); rebuild_state()
    elif a and a[0]=="ask" and len(a)>=4:        # ask <to> <from> <question...>
        print("thread:",ask(a[1],a[2]," ".join(a[3:]))); rebuild_state()
    elif a and a[0]=="reply" and len(a)>=5:      # reply <asker> <from> <thread> <answer...>
        print("replied:",reply(a[1],a[2]," ".join(a[4:]),a[3])); rebuild_state()
    elif a and a[0]=="questions" and len(a)>=2:  # questions <project> -> what others asked me
        qs=pending_questions(a[1]); print(f"pending questions for {a[1]}: {len(qs)}")
        for q in qs: print(f"  thread={q.get('thread')} from {q.get('from')}: {q.get('text')}")
    elif a and a[0]=="thread" and len(a)>=2:     # thread <id> -> full exchange
        for e in thread_log(a[1]): print(f"  [{e.get('role')}] {e.get('from')}: {e.get('text')}")
    elif a and a[0]=="recent": [print(e) for e in recent(int(a[1]) if len(a)>1 else 15)]
    elif a and a[0]=="active": print(active())
    elif a and a[0]=="log": print(log(a[1],a[2],a[3] if len(a)>3 else ""))
    else: print(__doc__)
