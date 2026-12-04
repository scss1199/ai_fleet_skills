#!/usr/bin/env python3
"""Persistent, secret-free circuit state for shared free API providers."""
import argparse,datetime,json,math,os,re,tempfile,threading,time
from email.utils import parsedate_to_datetime
from pathlib import Path
DEFAULT=Path(os.environ.get("AI_WORKSPACE",r"C:\ai_workspace"))/"_registry"/"free-api-health.json"
BILLING=re.compile(r"\b402\b|budget exhausted|insufficient[_ ]quota|credit balance|payment required",re.I)
# 2026-11-30: every 429 parked by failure count / a flat 900 s guess, though the server says when it clears (36 h ledger:
# 29 of 30 consecutive gemini 429 gaps were 900-1050 s = the guess expiring). Read the hint; else a graded ladder.
RETRY_MIN,RETRY_MAX=1.0,86400.0
TOUCH_S=600                          # a verdict that changes nothing but last_checked is written at most this often
LADDER=(90,120,600,3600,86400)       # cooldown by number of 429s in the rolling 24 h; a success clears it
UNAUTH_COOLDOWN=300
TIER_GATE=re.compile(r"\b403\b[^\n]{0,120}?(tier|billing|plan|upgrade|credit|payment|subscription)",re.I)   # billing-class like 402
_UNIT={"ms":.001,"s":1,"m":60,"h":3600,"d":86400}
_TOK=re.compile(r"(\d+(?:\.\d+)?)\s*(milliseconds?|ms|seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|[smhd])(?![a-z])",re.I)
_PROSE=re.compile(r"(?:try again|retry|reset|wait|available)\b[^\d]{0,30}?\b(?:in|after)\s+((?:\d+(?:\.\d+)?\s*[a-z]+(?:[\s,]+(?:and\s+)?)?)+)",re.I)
_GEMINI=re.compile(r'retryDelay"?\s*[:=]\s*"?(\d+(?:\.\d+)?)\s*(ms|s)?',re.I)
def _tok_secs(n,u):
 u=u.lower(); return float(n)*_UNIT["ms" if u.startswith(("ms","milli")) else u[0]]
def _header(headers,name):
 if not headers: return None
 try: v=headers.get(name)
 except Exception: v=None
 if v is None and hasattr(headers,"items"):
  for k,x in headers.items():
   if str(k).lower()==name: return x
 return v
def retry_after_s(status,headers=None,body=None,now=None):
 """Seconds until a 429/503 clears, from the server's own hint: Retry-After header (delta-seconds or HTTP-date),
 then Gemini `retryDelay`, then prose ("try again in 7m12s"). Clamped to [1, 86400]; None when there is no hint."""
 if status is not None and status not in (429,503): return None
 v=_header(headers,"retry-after"); sec=None
 if v is not None:
  try:
   f=float(str(v).strip()); sec=f if math.isfinite(f) else None
  except ValueError:
   try:
    dt=parsedate_to_datetime(str(v).strip())
    if dt.tzinfo is None: dt=dt.replace(tzinfo=datetime.timezone.utc)
    sec=dt.timestamp()-(time.time() if now is None else now)
   except (TypeError,ValueError,IndexError,OverflowError): sec=None
 if sec is None and body:
  t=body.decode("utf-8","replace") if isinstance(body,(bytes,bytearray)) else str(body)
  m=_GEMINI.search(t)
  if m: sec=float(m.group(1))*(.001 if (m.group(2) or "s").lower()=="ms" else 1)
  else:
   m=_PROSE.search(t)
   if m:
    toks=_TOK.findall(m.group(1))
    if toks: sec=sum(_tok_secs(n,u) for n,u in toks)
 return None if sec is None else min(RETRY_MAX,max(RETRY_MIN,sec))
def _status(detail):
 m=re.search(r"\((\d{3})[ )]",detail or ""); return int(m.group(1)) if m else None
class CircuitStore:
 def __init__(self,path=DEFAULT,threshold=2,cooldown=900,base=60,billing_cooldown=86400): self.path=Path(path); self.threshold=threshold; self.cooldown=cooldown; self.base=base; self.billing_cooldown=billing_cooldown; self.data=self._load()
 def _load(self):
  try:
   x=json.loads(self.path.read_text(encoding="utf-8")); return x if isinstance(x,dict) else {"version":1,"providers":{}}
  except (OSError,ValueError): return {"version":1,"providers":{}}
 def _refresh(self):
  """Re-read before a write: every Pool process loads the file once and saved its WHOLE dict, so a long-lived
  process put back other providers' stale entries (2026-10-27: an old open window outlived a later `ok`)."""
  disk=self._load().get("providers",{})
  if disk: self.data.setdefault("providers",{}).update(disk)
 def _entry(self,p): return self.data.setdefault("providers",{}).setdefault(p,{"failures":0,"open_until":0})
 def allowed(self,p,now=None): return float(self._entry(p).get("open_until",0)) <= (time.time() if now is None else now)
 _lock=threading.RLock()   # Pool.fan_out records from worker threads; json.dump must not see a dict mid-update
 def record(self,p,ok,detail="",now=None,retry_after=None):
  with self._lock:
   self._refresh()
   now=time.time() if now is None else now; e=self._entry(p); before=dict(e); e.update(last_checked=int(now),last_result="ok" if ok else "error",detail=detail[:160])
   if ok:
    e.update(failures=0,open_until=0)
    if "rl_until" in e: e.update(rl_hits=[],rl_until=0,rl_hint=0)   # a success clears the 429 ladder (optional fields: old readers ignore them)
   else:
    e["failures"]=int(e.get("failures",0))+1
    # 2026-10-27: a flat 900 s window shut gemini (the one steady provider) for 15 min after two 503 "high demand"
    # replies that cleared within seconds. Back off exponentially instead: 60 s, 120 s, ... capped at `cooldown`.
    if e["failures"]>=self.threshold: e["open_until"]=int(now+min(self.cooldown,self.base*2**(e["failures"]-self.threshold)))
    st=_status(detail)
    if st==401: e["open_until"]=math.ceil(now+UNAUTH_COOLDOWN)   # bad key: not transient, not a day either
    elif st==429:
     # 429 opens at once: the server's hint exactly, else the ladder step for this provider's 429 count in the last 24 h
     # A 429 answered while this provider's window is already open (fan_out workers, an in-flight request) is the
     # same refusal, not a new ladder step: five parallel 429s on one per-minute limit must not park it for a day.
     burst=now<float(e.get("rl_until",0))
     hits=[t for t in e.get("rl_hits",[]) if now-t<86400][-49:]+([] if burst else [now])
     cool=retry_after if retry_after else LADDER[min(max(len(hits),1),len(LADDER))-1]
     e["open_until"]=math.ceil(now+max(RETRY_MIN,min(RETRY_MAX,cool)))
     e.update(rl_hits=hits,rl_hint=int(retry_after or 0),rl_until=e["open_until"])
    # 2026-11-01: mistral answered 402 "API budget exhausted" 380 times at the 15-min cap. An account budget does not
    # clear in minutes, so billing-class refusals hold the circuit open for a day instead of re-probing ~96x/day.
    if BILLING.search(detail or "") or TIER_GATE.search(detail or ""): e["open_until"]=int(now+self.billing_cooldown)
   # each call used to rewrite the whole file to move one timestamp (2-3 times per article-relay tick)
   if "last_checked" in before and now-before["last_checked"]<TOUCH_S and {**before,"last_checked":0}=={**e,"last_checked":0}:
    e["last_checked"]=before["last_checked"]; return
   self.save()
 def rate_limit_clear(self,prefix,now=None):
  """True when `prefix` (or a `prefix:model` key) has had a 429 and its own window has ended or a success cleared it:
  the provider's measured state then supersedes api_budget's flat auto-park guess."""
  now=time.time() if now is None else now
  ends=[float(e["rl_until"]) for k,e in self.data.get("providers",{}).items() if (k==prefix or k.startswith(prefix+":")) and "rl_until" in e]
  return bool(ends) and max(ends)<=now
 def note(self,p,result,detail="",now=None):
  """Record a state that is not a call failure (e.g. `no-credentials`): never counts toward the threshold and
  never opens the circuit, so an empty key pool stops masquerading as a failing provider (2026-10-27 audit)."""
  with self._lock:
   self._refresh()
   now=time.time() if now is None else now; e=self._entry(p); e.update(last_checked=int(now),last_result=result,detail=detail[:160],failures=0,open_until=0)
   self.save()
 def save(self):
  self.path.parent.mkdir(parents=True,exist_ok=True); fd,name=tempfile.mkstemp(prefix=self.path.name,suffix=".tmp",dir=self.path.parent)
  try:
   with os.fdopen(fd,"w",encoding="utf-8") as f: json.dump(self.data,f,ensure_ascii=False,indent=2,sort_keys=True)
   os.replace(name,self.path)
  finally:
   if os.path.exists(name): os.unlink(name)
 def report(self):
  now=time.time(); ps={}
  for p,e in sorted(self.data.get("providers",{}).items()): ps[p]={"state":"open" if e.get("open_until",0)>now else "closed","failures":e.get("failures",0),"retry_after_seconds":max(0,int(e.get("open_until",0)-now)),"last_checked":e.get("last_checked"),"last_result":e.get("last_result","unknown"),"detail":e.get("detail","")}
  status="UNKNOWN" if not ps else ("DEGRADED" if any(x["last_result"]!="ok" or x["state"]=="open" for x in ps.values()) else "OK")
  return {"status":status,"providers":ps}
def main():
 p=argparse.ArgumentParser(); p.add_argument("status",nargs="?",default="status"); p.add_argument("--state",type=Path,default=DEFAULT); a=p.parse_args(); print(json.dumps(CircuitStore(a.state).report(),ensure_ascii=False,indent=2)); return 0
if __name__=="__main__": raise SystemExit(main())
