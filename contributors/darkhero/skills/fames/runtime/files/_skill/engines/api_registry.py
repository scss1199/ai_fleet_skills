#!/usr/bin/env python3
"""api_registry.py — provider-neutral, agent-neutral registry of CALLABLE APIs.

Two layers, deliberately split, because `_registry/secret-contract.json`
(federation.never_syncable + NO_BLANKET_COPY) forbids copying every secret to every box:

  CATALOG  `_registry/api-capability-manifest.json`   NAMES ONLY. git-synced.
           what exists fleet-wide: provider, endpoint schema, models, env NAME,
           placement class, required scope, owner.  Never a value.
  SEAT     `_registry/api-availability/<seat>.json`   NAMES ONLY. git-synced.
           what THIS machine can actually call right now (per-seat file, so
           ai_darkhero / ai_scar3 / ai_altos never merge-conflict).
  VALUES   `_secrets/api-matrix.json` + `_secrets/vault.json`  LOCAL, gitignored,
           ACL'd to SYSTEM+owner.  Never leaves the machine, never printed here.

So every seat reads the same catalog from git and knows exactly which credential it
lacks and how to mint it locally — without any secret ever being transported.

Usage:
  python api_registry.py sync               # preview only; writes nothing
  python api_registry.py sync --apply       # refresh seat file
  python api_registry.py sync --publish     # refresh seat + catalog (authority only)
  python api_registry.py list               # human table: callable / degraded / missing
  python api_registry.py doctor             # what this seat lacks + the exact local mint command
  python api_registry.py resolve <provider> # AVAILABLE_LOCAL | MISSING_LOCAL   (never the value)
  python api_registry.py txt <path>         # write the human-readable catalog (no values)

In-process API for CALLERS (the value stays in memory, is never logged):
  import api_registry; k = api_registry.key_for("openrouter")   # -> str | None

Authority: ai_darkhero (FAMES fleet rule). Contract: _registry/secret-contract.json.
"""
import argparse, datetime, json, os, socket, subprocess, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # co-located engines (_paths)
from _paths import API_MATRIX, VAULT, REGISTRY, ENGINES
from _atomicio import atomic_write

CATALOG = os.path.join(REGISTRY, "api-capability-manifest.json")
AVAIL_DIR = os.path.join(REGISTRY, "api-availability")
CONTRACT = os.path.join(REGISTRY, "secret-contract.json")
AUDIT = os.path.join(ENGINES, "credential-schema-audit.py")
AUTHORITY = "ai_darkhero"

# secret-contract.json federation.never_syncable — enforced at the single write chokepoint.
_FORBIDDEN = {"value", "key", "secret", "token", "password", "masked_value",
              "value_hash", "value_prefix", "value_length", "api_key", "raw"}


def seat():
    """Fleet seat id: AI_SEAT wins, else derived from hostname."""
    s = os.environ.get("AI_SEAT")
    if s:
        return s
    h = socket.gethostname().lower()
    for tag, name in (("dark-hero", "ai_darkhero"), ("darkhero", "ai_darkhero"),
                      ("scar3", "ai_scar3"), ("altos", "ai_altos")):
        if tag in h:
            return name
    return "host:" + h


def _load(path, default=None):
    try:
        return json.loads(open(path, encoding="utf-8-sig").read())
    except Exception:
        return default


def _assert_no_value(obj, where=""):
    """Chokepoint: nothing named like a secret may reach a synced file. Fail closed."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in _FORBIDDEN:
                raise SystemExit(f"CONTRACT VIOLATION: forbidden field '{k}' at {where}")
            _assert_no_value(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _assert_no_value(v, f"{where}[{i}]")


def _write_json(path, payload):
    _assert_no_value(payload, os.path.basename(path))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic_write(path, json.dumps(payload, indent=2, ensure_ascii=False))
    return path


# ---------------------------------------------------------------- value side (local only)

def key_for(provider, account=None):
    """Return a usable key for `provider` from the LOCAL matrix. In-process only — never print it."""
    m = _load(API_MATRIX, {}) or {}
    cands = [k for k in m.get("keys", [])
             if k.get("provider") == provider and k.get("key")
             and (account is None or k.get("account") == account)]
    for want in ("ok", "ratelimited", "untested"):
        for k in cands:
            if k.get("status") == want:
                return k["key"]
    return cands[0]["key"] if cands else None


# ---------------------------------------------------------------- catalog / availability

_CALLABLE = {"ok"}


def _llm_view():
    """(catalog_entries, seat_entries) from the local matrix. Accounts are COUNTED, never named."""
    m = _load(API_MATRIX, {}) or {}
    eps = m.get("endpoints", {})
    cat, av = {}, {}
    for p, ep in sorted(eps.items()):
        cat[p] = {"family": ep.get("family"), "schema": ep.get("schema"),
                  "url": ep.get("url"), "models": ep.get("models", []),
                  "class": "SHARE_DEV_VIA_LOCAL_VAULT", "source": "_secrets/api-matrix.json"}
    for k in m.get("keys", []):
        p = k.get("provider")
        e = av.setdefault(p, {"accounts": 0, "status": {}, "callable": False,
                              "last_known_callable": False, "evidence": {}})
        e["accounts"] += 1
        st = k.get("status", "untested")
        e["status"][st] = e["status"].get(st, 0) + 1
        health = k.get("health") or {}
        result = health.get("result")
        evidence = health.get("evidence")
        if st in _CALLABLE:
            e["last_known_callable"] = True
        if st == "ok" and evidence == "inference" and result == "ok":
            e["callable"] = True
        if result:
            label = f"{evidence or 'unknown'}:{result}"
            e["evidence"][label] = e["evidence"].get(label, 0) + 1
        cat.setdefault(p, {"family": k.get("family"), "schema": None, "url": None,
                           "models": [], "class": "SHARE_DEV_VIA_LOCAL_VAULT",
                           "source": "_secrets/api-matrix.json"})
    return cat, av


def _vault_view():
    """Top-level vault section names only (never their contents)."""
    v = _load(VAULT, {}) or {}
    return sorted(k for k in v if k not in ("version", "updated", "note"))


def _audit_rows(root):
    """Reuse the audited SSOT rather than re-deriving it (verified caller of the audit engine)."""
    tmp = os.path.join(os.environ.get("TEMP", "."), "api_registry_scan.json")
    r = subprocess.run([sys.executable, AUDIT, "scan", "--json", "--root", root, "--out", tmp],
                       capture_output=True, text=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    d = _load(tmp)
    if not d:
        raise SystemExit("scan failed: " + (r.stderr or "")[:300])
    return d.get("rows", [])


def _service_view(rows):
    cat, av = {}, {}
    for r in rows:
        if r.get("class") == "PUBLIC_NOT_SECRET":
            continue
        svc, name = r.get("service"), r.get("env_name")
        c = cat.setdefault(svc, {"env_names": [], "class": r.get("class"),
                                 "required_scope": r.get("required_scope"),
                                 "owner": r.get("owner"), "environments": []})
        if name not in c["env_names"]:
            c["env_names"].append(name)
        env = r.get("environment")
        if env not in c["environments"]:
            c["environments"].append(env)
        a = av.setdefault(svc, {"present": [], "missing": [], "partial": {}})
        pres = r.get("presence")
        if pres in ("PRESENT", "PRESENT_SHORT"):
            if name not in a["present"]:
                a["present"].append(name)
        elif pres == "MISSING":
            # a real .env that declares the name with no value -- record WHICH file,
            # so a name that is filled for 4 bots and empty for the 5th is still visible.
            a["partial"].setdefault(name, []).append(r.get("file"))
    for a in av.values():
        a["present"] = sorted(a["present"])
        a["missing"] = sorted(n for n in a["partial"] if n not in a["present"])   # nowhere on this box
        a["partial"] = {n: sorted(set(f))[:6] for n, f in sorted(a["partial"].items())
                        if n in a["present"]}                                     # value exists, gap elsewhere
    for c in cat.values():
        c["env_names"] = sorted(c["env_names"])
        c["environments"] = sorted(x for x in c["environments"] if x)
    return cat, av


def cmd_sync(args):
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    me = seat()
    rows = _audit_rows(args.root)
    lcat, lav = _llm_view()
    scat, sav = _service_view(rows)

    avail = {"seat": me, "generated": now, "note": "NAMES ONLY. values stay in this seat's _secrets/.",
             "llm_providers": lav, "services": sav, "vault_sections": _vault_view()}
    seat_path = os.path.join(AVAIL_DIR, me + ".json")

    if not args.apply and not args.publish:
        print(f"PREVIEW ONLY: seat={me} providers={len(lav)} services={len(sav)}")
        print(f"would write seat file: {seat_path}")
        print("catalog: unchanged (use --publish on " + AUTHORITY + ")")
        return 0

    p = _write_json(seat_path, avail)
    print(f"seat file: {p}")

    if args.publish:
        if me != AUTHORITY:
            raise SystemExit(f"--publish is authority-only ({AUTHORITY}); this seat is {me}")
        old = _load(CATALOG, {}) or {}
        cat = {"version": 1, "id": "api-capability-manifest", "generated": now,
               "authority": AUTHORITY, "contract": "_registry/secret-contract.json",
               "note": ("Fleet catalog of callable APIs. NAMES ONLY — federation.never_syncable "
                        "forbids values here. Each seat holds its own values in the local "
                        "gitignored _secrets/; see _registry/api-availability/<seat>.json."),
               "llm_providers": {**old.get("llm_providers", {}), **lcat},
               "services": {**old.get("services", {}), **scat}}
        print("catalog:  " + _write_json(CATALOG, cat))
    else:
        print("catalog:  unchanged (use --publish on " + AUTHORITY + ")")


def _rows_for_display():
    cat = _load(CATALOG, {}) or {}
    av = _load(os.path.join(AVAIL_DIR, seat() + ".json"), {}) or {}
    return cat, av


def cmd_list(args):
    cat, av = _rows_for_display()
    lav = av.get("llm_providers", {})
    print(f"# LLM providers (seat={av.get('seat', seat())}, generated={av.get('generated', 'UNKNOWN')})")
    print(f"{'provider':14}{'schema':14}{'keys':6}{'status':28}callable")
    for p, c in sorted(cat.get("llm_providers", {}).items()):
        a = lav.get(p, {})
        st = ",".join(f"{k}x{v}" for k, v in sorted(a.get("status", {}).items())) or "-"
        print(f"  {p:14}{str(c.get('schema') or '-'):14}{a.get('accounts', 0):<6}{st:28}"
              f"{'YES' if a.get('callable') else 'no'}")
    print("\n# services (non-LLM, non-public)")
    print(f"{'service':26}{'class':28}{'present':9}{'missing':9}partial")
    for s, c in sorted(cat.get("services", {}).items()):
        a = av.get("services", {}).get(s, {})
        print(f"  {s:26}{str(c.get('class')):28}{len(a.get('present', [])):<9}"
              f"{len(a.get('missing', [])):<9}{len(a.get('partial', {}))}")


def cmd_doctor(args):
    cat, av = _rows_for_display()
    me = av.get("seat", seat())
    gaps = []
    for p, c in sorted(cat.get("llm_providers", {}).items()):
        a = av.get("llm_providers", {}).get(p)
        if not a:
            gaps.append(("llm", p, "NO_KEY_ON_THIS_SEAT"))
        elif not a.get("callable"):
            gaps.append(("llm", p, "KEY_PRESENT_NOT_CALLABLE:" + ",".join(sorted(a.get("status", {})))))
    for s, c in sorted(cat.get("services", {}).items()):
        miss = av.get("services", {}).get(s, {}).get("missing", [])
        for n in miss:
            gaps.append(("service", f"{s}/{n}", c.get("class")))
    print(f"seat={me}  gaps={len(gaps)}")
    for kind, what, why in gaps:
        print(f"  {kind:8}{what:46}{why}")
    print("\nfix (run ON the seat that lacks it — values are never transported):")
    print("  LLM key      : python key-onboard.py <provider> --key-stdin      # key on stdin, never argv")
    print("  KEEP_PROVIDER_ONLY : leave it in Cloudflare/Vercel/GitHub; do NOT download it")
    print("  MINT_DEVICE_SCOPED : mint a NEW per-device credential at the provider console")


def cmd_resolve(args):
    print(f"{args.provider}: " + ("AVAILABLE_LOCAL" if key_for(args.provider) else "MISSING_LOCAL"))


def _txt(cat, av):
    me = av.get("seat", seat())
    L = []
    A = L.append
    A("=" * 78)
    A("  可調用 API 清單（人類閱讀用 · 不含任何金鑰值）")
    A(f"  seat={me}   catalog={cat.get('generated', 'UNKNOWN')}   seat_scan={av.get('generated', 'UNKNOWN')}")
    A("  金鑰值只存在本機 C:\\ai_workspace\\_secrets\\（gitignored、ACL 僅 SYSTEM+owner）")
    A("  本檔只列名稱／用途／狀態，任何欄位都不是憑證，可安全放桌面。")
    A("=" * 78)
    A("")
    A("【1】LLM / AI 供應商（本機現在打得通的）")
    A("-" * 78)
    lav = av.get("llm_providers", {})
    for p, c in sorted(cat.get("llm_providers", {}).items()):
        a = lav.get(p, {})
        mark = "可用" if a.get("callable") else ("有金鑰但不可用" if a.get("accounts") else "本機無金鑰")
        st = ", ".join(f"{k}×{v}" for k, v in sorted(a.get("status", {}).items())) or "-"
        A(f"  {p:<14}{mark:<16}金鑰數={a.get('accounts', 0)}  狀態={st}")
        A(f"      介面={c.get('schema') or '-'}  端點={c.get('url') or '-'}")
        if c.get("models"):
            A(f"      模型={', '.join(c['models'][:4])}")
    A("")
    A("【2】其他服務憑證（非 LLM · 只列 env 名稱）")
    A("-" * 78)
    for s, c in sorted(cat.get("services", {}).items()):
        a = av.get("services", {}).get(s, {})
        A(f"  {s}   [{c.get('class')}]  env={len(c.get('env_names', []))} 個"
          f"  本機有值={len(a.get('present', []))}  完全沒有={len(a.get('missing', []))}"
          f"  部分空白={len(a.get('partial', {}))}")
        if a.get("present"):
            A("      有值: " + ", ".join(a["present"]))
        if a.get("missing"):
            A("      完全沒有: " + ", ".join(a["missing"]))
        for n, files in (a.get("partial") or {}).items():
            A(f"      部分空白: {n} -> " + ", ".join(files))
    A("")
    A("【3】本機 vault 區段（只有名稱）")
    A("-" * 78)
    A("  " + (", ".join(av.get("vault_sections", [])) or "-"))
    A("")
    A("【4】三台機器怎麼共用")
    A("-" * 78)
    A("  名稱層（本檔的內容）走 git：_registry/api-capability-manifest.json")
    A("                              _registry/api-availability/<seat>.json")
    A("  值層永不同步：每台自己 `python key-onboard.py <provider> --key-stdin`")
    A("  production 金鑰留在 Cloudflare / Vercel / GitHub，不下載到任何一台。")
    A("")
    A("  查本機缺什麼： python C:\\ai_workspace\\_skill\\engines\\api_registry.py doctor")
    return "\n".join(L) + "\n"


def cmd_txt(args):
    cat, av = _rows_for_display()
    body = _txt(cat, av)
    low = body.lower()
    for bad in ("sk-", "ghp_", "bearer "):     # last-line guard before it lands on a Desktop
        if bad in low:
            raise SystemExit(f"CONTRACT VIOLATION: secret-shaped literal '{bad}' in text output")
    os.makedirs(os.path.dirname(os.path.abspath(args.path)), exist_ok=True)
    open(args.path, "w", encoding="utf-8-sig").write(body)
    print(f"wrote {args.path} ({len(body)} chars, 0 values)")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync"); s.add_argument("--publish", action="store_true")
    s.add_argument("--apply", action="store_true", help="write this seat's names-only availability")
    s.add_argument("--root", default=os.environ.get("AI_WORKSPACE", r"C:\ai_workspace"))
    sub.add_parser("list")
    sub.add_parser("doctor")
    r = sub.add_parser("resolve"); r.add_argument("provider")
    t = sub.add_parser("txt"); t.add_argument("path")
    a = ap.parse_args()
    {"sync": cmd_sync, "list": cmd_list, "doctor": cmd_doctor,
     "resolve": cmd_resolve, "txt": cmd_txt}[a.cmd](a)


if __name__ == "__main__":
    main()
