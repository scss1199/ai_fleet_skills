#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""jev_systemone.py — F1S's Jev lane as a typed-question adapter (operator pasted the TypeSafe/Jev docs 2026-10-31).

F1S says "Jev 只在挑選或排序時建議": Jev advises only when something is being picked or ranked. Until now that line
had no engine behind it. TypeSafe's Jev is a hosted "System One" model: it takes a `state` plus typed questions and
returns structured answers with no text generation — `choice` (option index + probabilities + confidence), `score`
(0-1 + confidence) and `noul` (0-1 truth probability). It is paid ($0.042 / Mtok input, output free, docs.typesafe.ai/
models) and this hub holds no TypeSafe key, so the same typed interface runs here on the FREE POOL first
(`_llm.Pool.chat_for(..., jsonmode=True)`): one JSON object per request, probabilities normalised, confidence clamped,
and every answer carries `provider` so a caller can tell a pool answer from a real Jev answer.

  python jev_systemone.py ask --state "<text or JSON>" --choice q1 "A|B|C" --score q2 "rubric" --noul q3 "claim"
  python jev_systemone.py ask ... --provider typesafe      # real Jev; UNKNOWN until token-onboard.py adds a key
  python jev_systemone.py probe                            # which providers can answer right now

Rules: probabilities are the model's estimate, never evidence (F1S ④: a verdict is UNKNOWN until checked); the adapter
never raises out of ask(): a pool failure returns answers of type "unknown" with the error text. No key values are
printed. Pure functions (`normalise`, `parse_answers`, `build_prompt`) are hermetically tested without a network.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
HUB = HERE.parents[1]
TYPESAFE_URL = "https://api.typesafe.ai/v1/systemone"
TYPESAFE_MODEL = "jev-1.14.0"          # pinned: docs say jev-latest moves when a release ships (2026-10-31)
POOL_TASK = "extract"                  # the pool route measured best at JSON extraction
QUESTION_TYPES = ("choice", "score", "noul")

PROMPT = """You are a System One decision model: you answer typed questions about a STATE with structured
probabilities only. No prose, no explanation, no text generation beyond the JSON object asked for.

STATE:
{state}

QUESTIONS (name -> type and question):
{questions}

Answer ONLY one JSON object: {{"answers": {{"<name>": <answer>, ...}}}} where
- a "choice" answer is {{"type":"choice","choice":<0-based index of the best option>,"probabilities":[<one number per option, sum 1>],"confidence":<0..1>}}
- a "score" answer is {{"type":"score","score":<0..1>,"confidence":<0..1>}}
- a "noul" answer is {{"type":"noul","noul":<0..1 probability that the statement is true>,"confidence":<0..1>}}
Use the STATE only. When the STATE does not settle a question, spread the probabilities and lower the confidence
instead of guessing. Every question name must appear exactly once."""


# ── pure helpers (tested) ──────────────────────────────────────────────────────────────────────────────────────────
def _clamp(x, lo=0.0, hi=1.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return lo
    if v != v:  # NaN
        return lo
    return max(lo, min(hi, v))


def normalise(probs, n: int) -> list[float]:
    """n non-negative numbers that sum to 1; junk or a wrong length -> uniform."""
    try:
        vals = [max(0.0, float(p)) for p in list(probs)[:n]]
    except (TypeError, ValueError):
        vals = []
    if len(vals) != n or sum(vals) <= 0:
        return [1.0 / n] * n if n else []
    total = sum(vals)
    return [round(v / total, 6) for v in vals]


def build_prompt(state, questions: dict) -> str:
    st = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False, indent=1)
    lines = []
    for name, q in questions.items():
        if q["type"] == "choice":
            opts = " | ".join(f"[{i}] {o}" for i, o in enumerate(q["options"]))
            lines.append(f"- {name}: choice — {q.get('question', 'which option fits the state best?')} options: {opts}")
        elif q["type"] == "score":
            lines.append(f"- {name}: score (0..1) — {q['question']}")
        else:
            lines.append(f"- {name}: noul (probability the statement is true) — {q['question']}")
    return PROMPT.format(state=st[:12000], questions="\n".join(lines))


def parse_answers(raw: str, questions: dict, provider: str) -> dict:
    """Model text -> {name: typed answer}. Missing or malformed answers become type "unknown" (never invented)."""
    text = str(raw or "")
    m = re.search(r"\{[\s\S]*\}", text)
    doc = {}
    if m:
        try:
            doc = json.loads(m.group(0))
        except ValueError:
            doc = {}
    got = doc.get("answers") if isinstance(doc, dict) else None
    if not isinstance(got, dict):
        got = doc if isinstance(doc, dict) else {}
    out = {}
    for name, q in questions.items():
        a = got.get(name)
        if not isinstance(a, dict):
            out[name] = {"type": "unknown", "error": "no answer", "provider": provider}
            continue
        conf = _clamp(a.get("confidence", 0.0))
        if q["type"] == "choice":
            n = len(q["options"])
            probs = normalise(a.get("probabilities") or [], n)
            try:
                idx = int(a.get("choice"))
            except (TypeError, ValueError):
                idx = -1
            if not 0 <= idx < n:
                idx = max(range(n), key=lambda i: probs[i]) if n else -1
            out[name] = {"type": "choice", "choice": idx, "option": q["options"][idx] if 0 <= idx < n else None,
                         "probabilities": probs, "confidence": conf, "provider": provider}
        elif q["type"] == "score":
            out[name] = {"type": "score", "score": _clamp(a.get("score")), "confidence": conf, "provider": provider}
        else:
            out[name] = {"type": "noul", "noul": _clamp(a.get("noul", a.get("probability"))), "confidence": conf,
                         "provider": provider}
    return out


def question(kind: str, text: str, options: list[str] | None = None) -> dict:
    if kind not in QUESTION_TYPES:
        raise ValueError(f"unknown question type {kind!r}")
    q = {"type": kind, "question": text}
    if kind == "choice":
        if not options or len(options) < 2:
            raise ValueError("a choice needs at least two options")
        q["options"] = [str(o) for o in options]
    return q


# ── providers ─────────────────────────────────────────────────────────────────────────────────────────────────────
def _pool():
    spec = importlib.util.spec_from_file_location("f1s_llm_pool", HERE / "_llm.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod.Pool()


def ask_pool(state, questions: dict, pool=None, max_tokens: int = 900) -> dict:
    """Typed answers from the free pool (jsonmode); '__ERR__' -> every answer unknown with the pool's reason."""
    pool = pool or _pool()
    raw = pool.chat_for(POOL_TASK, [{"role": "user", "content": build_prompt(state, questions)}], jsonmode=True,
                        max_tokens=max_tokens)
    if isinstance(raw, str) and raw.startswith("__ERR__"):
        return {"provider": "pool", "ok": False, "error": raw[:160],
                "answers": {n: {"type": "unknown", "error": raw[:120], "provider": "pool"} for n in questions}}
    return {"provider": "pool", "ok": True, "answers": parse_answers(raw, questions, "pool")}


def typesafe_key() -> str | None:
    """A TypeSafe key from the environment or the hub's api-matrix (value never printed). None = not onboarded."""
    key = os.environ.get("TYPESAFE_API_KEY")
    if key:
        return key
    try:
        doc = json.loads((HUB / "_secrets" / "api-matrix.json").read_text(encoding="utf-8-sig"))
        keys = doc.get("keys") or []
        rows = keys.get("typesafe", []) if isinstance(keys, dict) else             [r for r in keys if isinstance(r, dict) and str(r.get("provider") or r.get("service") or "").lower() == "typesafe"]
        for row in rows:
            if isinstance(row, dict) and row.get("status", "ok") == "ok" and (row.get("key") or row.get("value")):
                return str(row.get("key") or row.get("value"))
    except (OSError, ValueError):
        pass
    return None


def ask_typesafe(state, questions: dict, key: str | None = None, timeout: float = 60.0, opener=None) -> dict:
    """Real Jev over POST /v1/systemone. Without a key the result is UNKNOWN (never a pool answer in disguise)."""
    key = key or typesafe_key()
    if not key:
        return {"provider": "typesafe", "ok": False, "error": "TypeSafe key not onboarded (token-onboard.py request typesafe)",
                "answers": {n: {"type": "unknown", "error": "typesafe not onboarded", "provider": "typesafe"} for n in questions}}
    body = {"model": TYPESAFE_MODEL, "state": state,
            "questions": {n: ({"type": "choice", "options": q["options"], "question": q.get("question", "")}
                              if q["type"] == "choice" else {"type": q["type"], "question": q["question"]})
                          for n, q in questions.items()}}
    req = urllib.request.Request(TYPESAFE_URL, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), method="POST",
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as r:
            doc = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return {"provider": "typesafe", "ok": False, "error": f"HTTP {exc.code}",
                "answers": {n: {"type": "unknown", "error": f"HTTP {exc.code}", "provider": "typesafe"} for n in questions}}
    except Exception as exc:  # noqa: BLE001
        return {"provider": "typesafe", "ok": False, "error": type(exc).__name__,
                "answers": {n: {"type": "unknown", "error": type(exc).__name__, "provider": "typesafe"} for n in questions}}
    answers = parse_answers(json.dumps(doc.get("answers") or {}), questions, "typesafe")
    return {"provider": "typesafe", "ok": True, "model": doc.get("model"), "usage": doc.get("usage"), "answers": answers}


def pool_transport(request: dict, pool=None) -> dict:
    """TypeSafe wire format in, TypeSafe wire format out, answered by the free pool.

    The hub's Jev advisors (`_harness/runtime/jev_skill_advisor.py`, `jev_phase_advisor.py`, `jev_turn_router.py`)
    take an injectable `transport(request) -> response` and validate the response against TypeSafe's schema
    (noul: {type, noul}; choice: {type, choice=<option key>, probabilities={option: p} summing to 1 with the chosen
    option at the maximum, confidence}). This transport lets them run keyless. A question the pool could not answer
    raises ValueError (the advisor records a provider error) - an answer is never invented to satisfy the schema."""
    model = str(request.get("model") or TYPESAFE_MODEL)
    qs = request.get("questions") or {}
    internal, option_keys = {}, {}
    for name, q in qs.items():
        kind = str(q.get("type") or "")
        text = str(q.get("instructions") or q.get("question") or "")
        if kind == "choice":
            crit = q.get("criteria") or q.get("options") or {}
            keys = list(crit.keys()) if isinstance(crit, dict) else [str(k) for k in crit]
            labels = [f"{k}: {crit[k]}" if isinstance(crit, dict) else k for k in keys]
            if len(keys) < 2:
                raise ValueError(f"choice {name!r} needs two options")
            option_keys[name] = keys
            internal[name] = question("choice", text, labels)
        elif kind == "noul":
            crit = q.get("criteria") or {}
            if isinstance(crit, dict) and crit:
                text += " true=" + str(crit.get("true", "")) + " false=" + str(crit.get("false", ""))
            internal[name] = question("noul", text)
        elif kind == "score":
            internal[name] = question("score", text)
        else:
            raise ValueError(f"unsupported question type {kind!r} for {name!r}")
    res = ask_pool(request.get("state"), internal, pool=pool)
    if not res.get("ok"):
        raise ValueError(f"pool_unavailable: {res.get('error')}")
    answers = {}
    for name, a in res["answers"].items():
        if a.get("type") == "unknown":
            raise ValueError(f"pool_no_answer: {name}")
        if a["type"] == "noul":
            answers[name] = {"type": "noul", "noul": float(a["noul"])}
        elif a["type"] == "score":
            answers[name] = {"type": "score", "score": float(a["score"]), "confidence": float(a["confidence"])}
        else:
            keys = option_keys[name]
            probs = [float(x) for x in a["probabilities"]]
            probs[-1] = max(0.0, 1.0 - sum(probs[:-1]))             # exact sum for the advisor's isclose check
            best = max(range(len(keys)), key=lambda i: probs[i])
            answers[name] = {"type": "choice", "choice": keys[best], "probabilities": dict(zip(keys, probs)),
                             "confidence": float(a["confidence"])}
    return {"model": model, "answers": answers}


def gate_questions(query: str, passages: list[str]) -> dict:
    """Jev+RAG (article 39aa18cfd73c1e60, 2026-11-03): one request, the query as shared state, a score per retrieved
    passage ("does it help answer?") plus one noul on whether the evidence as a whole is sufficient."""
    qs = {f"p{i}": question("score", f"Does passage [{i}] contain evidence that helps answer the QUERY?")
          for i in range(len(passages))}
    qs["sufficient"] = question("noul", "The passages that help, taken together, are sufficient to answer the QUERY.")
    return qs


def gate_decision(answers: dict, n: int, threshold: float = 0.5) -> dict:
    """Pure: keep passages scoring >= threshold; an unknown score keeps the passage (fail open, never drop on no
    answer). insufficient only when the noul answered below 0.5 or nothing was kept on known scores."""
    keep, scores = [], []
    for i in range(n):
        a = answers.get(f"p{i}") or {}
        s = a.get("score") if a.get("type") == "score" else None
        scores.append(s)
        if s is None or s >= threshold:
            keep.append(i)
    suf = answers.get("sufficient") or {}
    p = suf.get("noul") if suf.get("type") == "noul" else None
    insufficient = (not keep and n > 0) or (p is not None and p < 0.5)
    return {"keep": keep, "scores": scores, "sufficient_p": p, "insufficient": insufficient}


def evidence_gate(query: str, passages: list[str], threshold: float = 0.5, provider: str = "pool", **kw) -> dict:
    """Filter retrieved passages before generation; the caller skips generation when result["insufficient"]."""
    if not passages:
        return {"keep": [], "scores": [], "sufficient_p": None, "insufficient": True, "provider": provider}
    state = {"QUERY": query, "passages": {f"[{i}]": p[:2000] for i, p in enumerate(passages)}}
    res = ask(state, gate_questions(query, passages), provider=provider, **kw)
    out = gate_decision(res.get("answers") or {}, len(passages), threshold)
    out["provider"] = res.get("provider", provider)
    out["ok"] = res.get("ok", False)
    return out


def ask(state, questions: dict, provider: str = "pool", **kw) -> dict:
    """provider: "pool" (default, free), "typesafe" (real Jev; UNKNOWN without a key), "auto" (typesafe if keyed, else pool)."""
    if provider == "auto":
        provider = "typesafe" if typesafe_key() else "pool"
    if provider == "typesafe":
        return ask_typesafe(state, questions, **kw)
    return ask_pool(state, questions, **kw)


def probe() -> dict:
    out = {"typesafe": {"ok": bool(typesafe_key()), "note": "key onboarded" if typesafe_key() else "no key: token-onboard.py request typesafe"}}
    try:
        pool = _pool()
        provs = [p for p in pool.available_providers() if p != "ollama"]
        out["pool"] = {"ok": bool(provs), "providers": provs}
    except Exception as exc:  # noqa: BLE001
        out["pool"] = {"ok": False, "error": type(exc).__name__}
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ask")
    a.add_argument("--state", required=True, help="text, or a JSON object / array")
    a.add_argument("--choice", nargs=2, action="append", metavar=("NAME", "OPTIONS"), default=[], help="options separated by |")
    a.add_argument("--score", nargs=2, action="append", metavar=("NAME", "RUBRIC"), default=[])
    a.add_argument("--noul", nargs=2, action="append", metavar=("NAME", "STATEMENT"), default=[])
    a.add_argument("--provider", choices=("pool", "typesafe", "auto"), default="pool")
    sub.add_parser("probe")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    if args.cmd == "probe":
        print(json.dumps(probe(), ensure_ascii=False, indent=1))
        return 0
    state = args.state
    try:
        state = json.loads(args.state)
    except ValueError:
        pass
    qs = {}
    for name, opts in args.choice:
        qs[name] = question("choice", "which option fits the state best?", [o.strip() for o in opts.split("|")])
    for name, rubric in args.score:
        qs[name] = question("score", rubric)
    for name, stmt in args.noul:
        qs[name] = question("noul", stmt)
    if not qs:
        ap.error("at least one --choice / --score / --noul question")
    print(json.dumps(ask(state, qs, provider=args.provider), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
