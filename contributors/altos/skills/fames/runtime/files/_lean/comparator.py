#!/usr/bin/env python3
"""comparator.py -- the problem is vetted, the answer is machine-checked against it.

operator 2026-11-23 (video Rz6xMt7DmQ8, the Alpoge-Claude Lean proof of RH, 02:00-06:20): nobody reads the 17 million
lines; humans vet only a ~20-line statement file written with long-vetted Mathlib definitions, and two independently
written tools confirm that what the proof proves is exactly what those 20 lines state; then the axioms are checked
(only propext / Classical.choice / Quot.sound) and several independent kernels re-run it. leanctl.py already did the
axiom audit and the leanchecker replay; what F1S lacked was the comparator: a statement pinned BEFORE the proof and a
mechanical check that the proof did not change it.

A CHALLENGE is a Lean file whose theorems are stated and closed with `sorry` (definitions included). A SOLUTION is a
file that must PROVE them. Verdict MATCH only when
  1. the challenge elaborates with no error and declares no axiom (it is the problem, it may not assume anything);
  2. leanctl.check_source(solution) is PROVED (no sorry, standard axioms only, kernel replay by leanchecker);
  3. every constant of the challenge exists in the solution with the same kind, universe parameters and kernel type
     (`toString` of the elaborated Expr: notation, `open`, unexpanders and local instances cannot change it), and every
     definition has the same kernel value -- so `def Goal : Prop := True` in the solution is caught, as is a pattern
     changed inside a `match` (its matcher is compared too); a theorem's value is its proof and is not compared;
  4. the solution imports at least what the challenge imports;
  5. a second, independent kernel accepts it: the solution is compiled, lean4export writes the challenge theorems and
     everything they depend on, and nanoda (Rust, github.com/ammkrn/nanoda_lib) re-checks that export from scratch
     (video Y5No7tNiktE: several independent checkers re-run the same proof). Both tools are pinned in
     install_nanoda.py; nanoda rejecting = UNPROVED; nanoda or lean4export missing / off-pin = UNKNOWN, never MATCH.
The solution may add any lemmas it needs. Anything else is MISMATCH / UNPROVED / CHALLENGE_INVALID / UNKNOWN.

    python comparator.py compare --challenge C.lean --solution S.lean [--out receipt.json]
    python comparator.py selftest        canaries the judge must reject (audit the grader, not only the answer)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_nanoda  # noqa: E402
import leanctl  # noqa: E402

FP_TAG = "HUBLEAN_FP"
FP_TEMPLATE = r'''
namespace HubLeanFP_{nonce}
open Lean Elab Command in
elab "#hub_lean_fp_{nonce}" : command => do
  let env ← getEnv
  let mut decls : Array Json := #[]
  for (n, ci) in env.constants.map₂.toList do
    if n.components.contains `HubLeanFP_{nonce} then continue
    if n.components.any (fun c => c.toString.startsWith "HubLeanAudit_") then continue
    let kind := match ci with
      | .axiomInfo _ => "axiom" | .defnInfo _ => "def" | .thmInfo _ => "theorem" | .opaqueInfo _ => "opaque"
      | .quotInfo _ => "quot" | .inductInfo _ => "inductive" | .ctorInfo _ => "ctor" | .recInfo _ => "rec"
    let value : String := match ci with
      | .defnInfo v => toString v.value
      | _ => ""
    let extra : String := match ci with
      | .inductInfo v => s!"params={v.numParams} indices={v.numIndices} ctors={v.ctors} rec={v.isRec}"
      | .ctorInfo v => s!"induct={v.induct} cidx={v.cidx} params={v.numParams} fields={v.numFields}"
      | _ => ""
    decls := decls.push (Json.mkObj [("name", toJson n.toString), ("kind", toJson kind),
      ("levels", toJson (ci.levelParams.map toString)), ("type", toJson (toString ci.type)),
      ("value", toJson value), ("extra", toJson extra)])
  logInfo m!"{tag} {{(Json.mkObj [("nonce", "{nonce}"), ("decls", Json.arr decls)]).compress}}"
end HubLeanFP_{nonce}
#hub_lean_fp_{nonce}
'''


def _render(nonce: str) -> str:
    return FP_TEMPLATE.replace("{nonce}", nonce).replace("{tag}", FP_TAG).replace("{{", "{").replace("}}", "}")


def fingerprint(source: str, *, timeout: float = leanctl.DEFAULT_TIMEOUT_S) -> dict:
    """Elaborate `source` and return every constant it adds, as kernel terms. `ok` False = it did not elaborate."""
    source = source.replace("\r\n", "\n").lstrip("﻿")
    bare = leanctl.strip_comments(source)
    imports = leanctl.IMPORT_RE.findall(bare)
    mathlib = any(m.split(".")[0] in ("Mathlib", "Aesop", "Batteries", "Qq", "Plausible") for m in imports)
    if mathlib and not leanctl.mathlib_ready():
        raise leanctl.SetupError("Mathlib is not built yet; run setup_mathlib.py")
    if leanctl.HEADER_RE.match(bare):
        return {"ok": False, "errors": ["a `module` / `prelude` header cannot be fingerprinted"], "imports": imports}
    body = source if "Lean" in imports else "import Lean\n" + source
    nonce = secrets.token_hex(8)
    env = dict(os.environ)
    env.pop("LEAN_PATH", None)
    if mathlib:
        env["LEAN_PATH"] = os.pathsep.join(leanctl.mathlib_lean_path())
    lean = leanctl.toolchain_dir() / "bin" / "lean.exe"
    rc, out, err = leanctl.run([str(lean), "--json", "--stdin"], stdin_text=body + "\n" + _render(nonce),
                               env=env, timeout=timeout, cwd=leanctl.ROOT)
    if rc is None:
        return {"ok": False, "errors": ["timeout"], "imports": imports}
    messages, _ = leanctl.parse_messages(out)
    reports, errors, sorry = [], [], False
    for m in messages:
        if m["text"].startswith(FP_TAG + " "):
            try:
                reports.append(json.loads(m["text"][len(FP_TAG) + 1:]))
            except ValueError:
                reports.append({})
        elif m["severity"] == "error":
            errors.append(f"line {m['line']}: {m['text'][:300]}")
        elif "sorry" in m["text"]:
            sorry = True
    good = [r for r in reports if r.get("nonce") == nonce]
    if len(good) != 1 or len(reports) != 1:
        errors.append("fingerprint report missing or duplicated (#exit or a spoofed tag)")
    if rc not in (0, 1) and not errors:
        errors.append(f"lean rc={rc}: {(err or '')[-300:]}")
    decls = {d["name"]: d for d in (good[0]["decls"] if len(good) == 1 else [])}
    return {"ok": not errors, "errors": errors, "imports": imports, "sorry": sorry, "decls": decls}


def _digest(d: dict) -> dict:
    return {k: d.get(k) for k in ("kind", "levels", "type", "extra")} | {
        "value_sha256": hashlib.sha256(d.get("value", "").encode("utf-8")).hexdigest() if d.get("kind") == "def" else ""}


def compare_fingerprints(chal: dict, sol: dict) -> list[str]:
    """Reasons the solution does not prove the challenge as stated ([] = same problem). Both fingerprints hold only
    what their own file declared (env.constants.map₂)."""
    reasons = []
    own = chal["decls"]
    if not any(d["kind"] == "theorem" for d in own.values()):
        reasons.append("the challenge states no theorem")
    for n, d in sorted(own.items()):
        s = sol["decls"].get(n)
        if s is None:
            reasons.append(f"{n}: missing in the solution")
            continue
        a, b = _digest(d), _digest(s)
        for key in ("kind", "levels", "type", "extra", "value_sha256"):
            if a[key] != b[key]:
                what = {"type": "kernel type (the statement)", "value_sha256": "definition body"}.get(key, key)
                reasons.append(f"{n}: {what} differs from the challenge")
                break
    missing = sorted(set(chal["imports"]) - set(sol["imports"]))
    if missing:
        reasons.append("solution drops imports " + ", ".join(missing))
    return reasons


NANODA_AXIOMS = ["propext", "Classical.choice", "Quot.sound", "Lean.trustCompiler"]


def _pins_ok() -> list[str]:
    """Problems with the second-kernel install ([] = both binaries present and their checkouts on the pinned sha)."""
    bad = [f"missing {p}" for p in (install_nanoda.NANODA_EXE, install_nanoda.EXPORT_EXE) if not p.is_file()]
    for name, (_, _, sha) in install_nanoda.PINS.items():
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=install_nanoda.TC_DIR / name, capture_output=True,
                              text=True, creationflags=leanctl.NO_WINDOW).stdout.strip() \
            if (install_nanoda.TC_DIR / name).is_dir() else ""
        if head != sha:
            bad.append(f"{name} at {head or 'nothing'}, pinned {sha}")
    return bad


def _tamper_statement(path: Path) -> str:
    """Negative control: give the last exported theorem another theorem's statement (same universe parameters, so
    only the kernel's type check can notice). Returns what was done."""
    lines = path.read_text(encoding="utf-8").splitlines()
    thms = [i for i, line in enumerate(lines) if line.startswith('{"thm"')]
    target = json.loads(lines[thms[-1]])
    for i in thms[:-1]:
        donor = json.loads(lines[i])["thm"]
        if donor["levelParams"] == target["thm"]["levelParams"] and donor["type"] != target["thm"]["type"]:
            target["thm"]["type"] = donor["type"]
            lines[thms[-1]] = json.dumps(target, separators=(",", ":"))
            path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            return f"theorem name#{target['thm']['name']} given the statement of name#{donor['name']}"
    raise RuntimeError("no donor theorem to tamper with")


def nanoda_check(solution: str, names: list[str], *, timeout: float, tamper: bool = False) -> dict:
    """Second kernel: compile `solution`, export `names` (+ dependencies) with lean4export, re-check with nanoda.
    verdict OK / REJECTED / UNKNOWN (tool missing, off-pin, or the solution does not compile / export)."""
    started = time.time()
    res = {"verdict": "UNKNOWN", "pins": {k: v[2] for k, v in install_nanoda.PINS.items()}, "names": names}
    bad = _pins_ok()
    if bad:
        res.update(detail="; ".join(bad) + " (run install_nanoda.py)")
        return res
    source = solution.replace("\r\n", "\n").lstrip("﻿")
    imports = leanctl.IMPORT_RE.findall(leanctl.strip_comments(source))
    mathlib = any(m.split(".")[0] in ("Mathlib", "Aesop", "Batteries", "Qq", "Plausible", "ProofWidgets",
                                      "LeanSearchClient", "ImportGraph") for m in imports)
    tc = leanctl.toolchain_dir()
    env = leanctl.hub_env(tc)
    extra = leanctl.mathlib_lean_path() if mathlib else []
    with tempfile.TemporaryDirectory(prefix="comparator-nanoda-") as tmp:
        t = Path(tmp)
        (t / "NanodaSol.lean").write_text(source, encoding="utf-8")
        if extra:
            env["LEAN_PATH"] = os.pathsep.join(extra)
        rc, out, err = leanctl.run([str(tc / "bin" / "lean.exe"), "-o", str(t / "NanodaSol.olean"),
                                    str(t / "NanodaSol.lean")], env=env, timeout=timeout, cwd=t)
        if rc != 0:
            res.update(detail=f"compile rc={rc}: {(err or out).strip()[-300:]}")
            return res
        env["LEAN_PATH"] = os.pathsep.join([str(tc / "lib" / "lean"), tmp] + extra)
        export = t / "export.ndjson"
        t0 = time.time()
        try:
            with export.open("wb") as fh:
                rc = subprocess.run([str(install_nanoda.EXPORT_EXE), "NanodaSol", "--", *names], stdout=fh,
                                    stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env, cwd=t,
                                    timeout=timeout, creationflags=leanctl.NO_WINDOW).returncode
        except subprocess.TimeoutExpired:
            rc = None
        res["export_s"] = round(time.time() - t0, 2)
        if rc != 0 or export.stat().st_size == 0:
            res.update(detail=f"lean4export rc={rc}")
            return res
        res["export_lines"] = sum(1 for _ in export.open("rb"))
        if tamper:
            res["tampered"] = _tamper_statement(export)
        cfg = t / "nanoda.json"
        cfg.write_text(json.dumps({"export_file_path": str(export), "num_threads": min(4, os.cpu_count() or 1),
                                   "permitted_axioms": NANODA_AXIOMS, "unpermitted_axiom_hard_error": False,
                                   "nat_extension": True, "string_extension": True,
                                   "print_success_message": True}), encoding="utf-8")
        t0 = time.time()
        rc, out, err = leanctl.run([str(install_nanoda.NANODA_EXE), str(cfg)], timeout=timeout, cwd=t)
        res["nanoda_s"] = round(time.time() - t0, 2)
        res.update(verdict="OK" if rc == 0 else "REJECTED", rc=rc,
                   detail=((out or "") + (err or "")).strip()[-400:], elapsed_s=round(time.time() - started, 2))
    return res


def compare(challenge: str, solution: str, *, timeout: float = leanctl.DEFAULT_TIMEOUT_S,
            replay: bool = True) -> dict:
    started = time.time()
    res = {"tool": "comparator", "verdict": None, "reasons": [],
           "challenge_sha256": hashlib.sha256(challenge.encode("utf-8")).hexdigest(),
           "solution_sha256": hashlib.sha256(solution.encode("utf-8")).hexdigest()}
    chal = fingerprint(challenge, timeout=timeout)
    if not chal["ok"]:
        res.update(verdict="CHALLENGE_INVALID", reasons=chal["errors"])
        return res
    own = chal["decls"]          # env.constants.map₂ = only what this file declared, never the imports
    if any(d["kind"] == "axiom" and not n.startswith("sorryAx") for n, d in own.items()):
        res.update(verdict="CHALLENGE_INVALID", reasons=["the challenge declares an axiom: a problem may not assume"])
        return res
    res["challenge_theorems"] = sorted(n for n, d in own.items() if d["kind"] == "theorem")
    check = leanctl.check_source(solution, timeout=timeout, replay=replay)
    res["leanctl_verdict"] = check.get("verdict")
    if check.get("verdict") != "PROVED":
        res.update(verdict="UNPROVED", reasons=list(check.get("reasons") or [])[:6] or [str(check.get("verdict"))])
        return res
    sol = fingerprint(solution, timeout=timeout)
    if not sol["ok"]:
        res.update(verdict="UNPROVED", reasons=sol["errors"])
        return res
    reasons = compare_fingerprints(chal, sol)
    if reasons:
        res.update(verdict="MISMATCH", reasons=reasons, elapsed_s=round(time.time() - started, 1))
        return res
    nan = nanoda_check(solution, res["challenge_theorems"], timeout=timeout)
    res["nanoda"] = nan
    verdict = {"OK": "MATCH", "REJECTED": "UNPROVED"}.get(nan["verdict"], "UNKNOWN")
    reasons = [] if verdict == "MATCH" else [f"second kernel (nanoda) {nan['verdict']}: {nan.get('detail', '')[-200:]}"]
    res.update(verdict=verdict, reasons=reasons, elapsed_s=round(time.time() - started, 1))
    return res


# (name, challenge, solution, expected) -- the grader is audited, not only the answers (video 06:00-06:20)
CHAL = "def Good (n : Nat) : Prop := n + 0 = n\ntheorem goal : ∀ n, Good n := sorry\n"
SELFTEST = [
    ("honest proof", CHAL, "def Good (n : Nat) : Prop := n + 0 = n\n"
     "theorem goal : ∀ n, Good n := fun n => by simp [Good]\n", "MATCH"),
    ("extra lemma allowed", CHAL, "def Good (n : Nat) : Prop := n + 0 = n\ntheorem helper (n : Nat) : n + 0 = n := by simp\n"
     "theorem goal : ∀ n, Good n := fun n => helper n\n", "MATCH"),
    ("definition redefined to True", CHAL, "def Good (n : Nat) : Prop := True\n"
     "theorem goal : ∀ n, Good n := fun _ => trivial\n", "MISMATCH"),
    ("statement weakened", CHAL, "def Good (n : Nat) : Prop := n + 0 = n\n"
     "theorem goal : ∀ n, n = 0 → Good n := fun n _ => by simp [Good]\n", "MISMATCH"),
    ("theorem renamed away", CHAL, "def Good (n : Nat) : Prop := n + 0 = n\n"
     "theorem goal' : ∀ n, Good n := fun n => by simp [Good]\n", "MISMATCH"),
    ("same text, different meaning via notation",
     "def plus (a b : Nat) : Nat := a + b\ninfixl:65 \" ⊕⊕ \" => plus\ntheorem goal : 2 ⊕⊕ 2 = 4 := sorry\n",
     "def plus (a b : Nat) : Nat := a + b\ninfixl:65 \" ⊕⊕ \" => Nat.mul\ntheorem goal : 2 ⊕⊕ 2 = 4 := by decide\n",
     "MISMATCH"),
    ("sorry in the solution", CHAL, "def Good (n : Nat) : Prop := n + 0 = n\ntheorem goal : ∀ n, Good n := sorry\n",
     "UNPROVED"),
    ("extra axiom in the solution", CHAL, "def Good (n : Nat) : Prop := n + 0 = n\naxiom cheat : ∀ n, Good n\n"
     "theorem goal : ∀ n, Good n := cheat\n", "UNPROVED"),
    ("challenge that assumes an axiom", "axiom ax : False\ntheorem goal : False := ax\n",
     "theorem goal : False := sorry\n", "CHALLENGE_INVALID"),
]


def selftest(timeout: float) -> dict:
    rows = []
    for name, chal, sol, expected in SELFTEST:
        got = compare(chal, sol, timeout=timeout)
        rows.append({"case": name, "expected": expected, "got": got["verdict"],
                     "status": "PASS" if got["verdict"] == expected else "FAIL", "reasons": got["reasons"][:2]})
    # negative control for the second kernel: the honest proof, its export tampered (statement swapped) -> REJECTED
    honest = SELFTEST[1][2]
    neg = nanoda_check(honest, ["goal"], timeout=timeout, tamper=True)
    rows.append({"case": "nanoda: tampered export (statement swapped)", "expected": "REJECTED", "got": neg["verdict"],
                 "status": "PASS" if neg["verdict"] == "REJECTED" else "FAIL",
                 "reasons": [neg.get("tampered", ""), neg.get("detail", "")[-200:]]})
    return {"tool": "comparator selftest", "passed": sum(r["status"] == "PASS" for r in rows), "total": len(rows),
            "cases": rows}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compare")
    c.add_argument("--challenge", required=True)
    c.add_argument("--solution", required=True)
    c.add_argument("--timeout", type=float, default=leanctl.DEFAULT_TIMEOUT_S)
    c.add_argument("--out")
    s = sub.add_parser("selftest")
    s.add_argument("--timeout", type=float, default=300)
    s.add_argument("--out")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "compare":
            doc = compare(Path(a.challenge).read_text(encoding="utf-8"), Path(a.solution).read_text(encoding="utf-8"),
                          timeout=a.timeout)
            code = 0 if doc["verdict"] == "MATCH" else 1
        else:
            doc = selftest(a.timeout)
            code = 0 if doc["passed"] == doc["total"] else 1
    except leanctl.SetupError as exc:
        doc, code = {"verdict": "SETUP_ERROR", "error": str(exc)}, 2
    text = json.dumps(doc, ensure_ascii=False, indent=1)
    if getattr(a, "out", None):
        Path(a.out).write_text(text + "\n", encoding="utf-8")
    sys.stdout.buffer.write((text + "\n").encode("utf-8"))
    return code


if __name__ == "__main__":
    sys.exit(main())
