---
name: lean-math-prover
description: >-
  Machine-checked mathematics with the hub's local Lean 4 + Mathlib install (C:/ai_workspace/_lean).
  One command, JSON out, zero model tokens: the Lean kernel accepts a proof or reports where it
  breaks. Use when a task needs a claim PROVED rather than argued (algebraic identity, inequality,
  number theory, logic, combinatorics, bit-vector facts), when checking a model-written proof, or
  as an exact calculator (#eval on big integers and rationals). Keywords: lean, mathlib, theorem,
  prove, proof, formal verification, 數學證明, 定理, 形式化驗證, 證明檢查.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: on-demand
    token_budget: zero
    required: false
    engine: C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe leanctl
    registry: _lean/evidence/
    seat: ai_darkhero
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# lean-math-prover

> **One-liner:** `C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe leanctl check --file proof.lean --out receipt.json`
> Full contract: `C:/ai_workspace/_lean/README.md`. No PATH, elan or environment setup is needed;
> any agent with a shell can call it (Claude Code, Codex, Cursor, DSH local models, scripts).

Lean checks proofs; it does not invent them. You write the statement and the proof, the kernel
decides. Iterate on the error messages until the verdict is `PROVED`, or report that you could not
prove it.

## Commands

```
C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe leanctl check --file proof.lean [--out receipt.json]
C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe leanctl check --stdin < proof.lean
C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe leanctl --ascii check --file proof.lean    # cp950 / legacy consoles
C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe leanctl info                                # versions, Mathlib readiness
C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe leanctl selftest --require-mathlib          # 31 live controls
C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe leanctl exec --cwd C:/path/proj lake -- build
```

Write the source to a **UTF-8 file** and pass it with `--file`. Avoid `--code` and avoid piping
from Windows PowerShell 5.1: both turn `ℝ ∀ ≤ ⟨` into `?`, and Lean then fails on syntax. A file
written by PowerShell `>` / `Out-File` (UTF-16 with BOM) is accepted; a cp950 file is refused
with `INPUT_ERROR`. `import Mathlib…` in the source turns Mathlib on by itself. stdout is always
one JSON document, whatever goes wrong.

## Minimal file

A longer working sample (induction, a Mathlib lemma) is at `C:/ai_workspace/_lean/examples/demo.lean`.

```lean
import Mathlib

theorem sq_sum (a b : ℝ) : (a + b) ^ 2 = a ^ 2 + 2 * a * b + b ^ 2 := by ring

theorem amgm2 (x y : ℝ) : 2 * x * y ≤ x ^ 2 + y ^ 2 := by nlinarith [sq_nonneg (x - y)]
```

## Reading the result (fail closed)

| verdict | exit | what you may say |
|---|---|---|
| `PROVED` | 0 | "formally verified" — quote `audit.theorems[].statement` (an entry with `synthetic: false`), pass on `cautions`, cite the `--out` receipt |
| `CHECKED` | 0 | "Lean computed this" (`#eval`/`#check` output is in `messages[]`); nothing was proved. A file with only `def`s or a `structure` lands here too |
| `FAILED` | 1 | not proved; `messages[]` holds the error and the unsolved goal (1-based `line`) |
| `INCOMPLETE` | 1 | `sorry`/`admit` present: nothing was proved |
| `UNSOUND_AXIOMS` | 1 | own `axiom`, `native_decide`, `decide +native`, or a SAT-backed `bv_decide` |
| `UNVERIFIED` | 1 | `example`, `#guard_msgs`, `set_option debug.*`, `#exit`, a Lean crash, or a broken audit |
| `UNSUPPORTED` / `TIMEOUT` / `ELABORATED` | 1 | not a proof verdict; see README |
| `INPUT_ERROR` | 2 | the call was unusable (bad arguments, unreadable or non-UTF-8 file): nothing was checked — fix the call, read `error` |
| `SETUP_ERROR` | 2 | install problem: run `info`, then README "Rebuild / upgrade" |
| `INTERNAL_ERROR` | 2 | a leanctl bug: nothing was checked; report `error` to the curator |

Exit 2 says nothing about the mathematics. With `--out`, an exit-2 error overwrites the receipt,
so an older `PROVED` at that path never stands in for the current run.

## What exactly was proved — read these before you repeat a statement

`audit.theorems[]` is what the kernel accepted, printed by the checker itself (default options,
root namespace, nothing opened). Per entry:

| field | read it as |
|---|---|
| `statement` | the proposition. Quote this, never your own prompt |
| `statement_typed` | same statement with the type of every numeral: `(2 : ℝ) ^ (1 / 2 : ℕ) = (1 : ℝ)` shows that `1 / 2` was natural-number division. Check it whenever numerals, `/` or `-` appear |
| `local_deps` | definitions of **your file** the statement mentions. `theorem rh : RH` with `def RH : Prop := True` proves nothing about Riemann: quote those definitions with the claim |
| `shadow_instances` | your file redefined `+`, a numeral, … for an imported type (`instance : Add Nat`). The statement does not mean what it looks like; do not report it as ordinary arithmetic |
| `statement_form` | `pretty` normally; `no_notation` / `kernel` when the file registers its own notation or printing code, or uses a shadow instance. `statement_pretty` then holds the rendering not to trust |
| `synthetic: true` | Lean generated it (`Foo.mk.injEq`); it is not your result |

`cautions` says the same in words and never changes the verdict: empty for a plain file, and
whatever it holds goes into your report next to the claim. On `FAILED` / `INCOMPLETE` the list
still shows what the file declares — none of it is proved. At most 40 theorems are listed
(`theorems_total`, `theorems_truncated`): split a larger file.

## Red lines

- **Only `PROVED` may be reported as proved or formally verified.** Every other verdict, (Lean `FamesKernel.lean` math_needs_proved)
  `CHECKED` included, proves nothing. Never paraphrase a failed run as "mostly verified".
- **State each result as a named `theorem`. `example` is refused even when correct**: it leaves
  nothing to audit or cite.
- **Never "fix" a failing proof with `sorry`, a new `axiom`, `native_decide`, a `debug.*` option (`hk_lean leanctl` receipt)
  or `#guard_msgs`.** The checker refuses all of them. Report the failure instead.
- **`PROVED` covers the Lean statement, not your informal claim.** Read the statement back from
  `audit.theorems[]` (section above). Traps: `ℕ` subtraction truncates (`2 - 3 = 0`), `/` on
  `ℕ`/`ℤ` floors, `1 / 0 = 0` in a field, a contradictory hypothesis proves anything.
- **Prove facts about Mathlib's definitions, not about look-alikes you define yourself.** Do not
  declare `notation`/`infix`, unexpanders, delaborators, or instances for imported types
  (`instance : Add Nat`) in a file you want verified: the receipt unmasks them (`local_deps`,
  `shadow_instances`, `pp_extensions`, `cautions`) and the claim becomes worthless.
- The checker guards against sloppy or hallucinated proofs, not against a source that ships its
  own macros or metaprograms (`text_flags` lists those keywords). Do not write them to get a pass.
- `_lean/` is shared by the whole fleet: do not edit the toolchain, `hubmath/` or `state/` from
  a task. Upgrades go through `hk_lean install` + `setup_mathlib.py` (curator lane).

## AI and formal mathematics — what the public record says (read 2026-10-20)

Facts read on 2026-10-20 from the pages named; quote them, do not improve them.

- IMO 2024: AlphaProof / AlphaGeometry reached silver standard (28 points, 4 of 6) only after experts
  translated the problems into Lean, and the run took two to three days
  (deepmind.google/discover/blog/advanced-version-of-gemini-with-deep-think-officially-achieves-gold-medal-standard-at-the-international-mathematical-olympiad/).
- IMO 2025: Gemini Deep Think scored 35 of 42 in natural language within the 4.5-hour limit, graded by IMO
  coordinators; the same post states the limit: "their review does not extend to validating our system,
  processes, or underlying model". The Wikipedia IMO article (oldid 1380234070) records that OpenAI's
  parallel gold claim had not been evaluated when announced and one of its solutions was later graded zero,
  and that Terence Tao and Kevin Buzzard cautioned the claims were not reproducible experimental conditions.
- Lean itself can be wrong: in 2026 a purported Collatz disproof was announced as Lean-verified and became
  invalid once kernel soundness bug #14576 was fixed (en.wikipedia.org/wiki/Lean_(proof_assistant), oldid
  1374563227). The same page: Mathlib held over 210,000 theorems as of May 2025; AlphaProof (2024) and
  DeepSeek-Prover-V2 (2025) prove in Lean.

Rules this adds to the skill:

- A `PROVED` receipt is a statement about one kernel build: always report the toolchain line from (`hk_lean leanctl` receipt toolchain field)
  `hk_lean leanctl info` next to the verdict, and re-run the file after any Lean upgrade before repeating the
  claim. "Kernel accepted" is not "sound under every kernel".
- A natural-language proof graded by humans (the 2025 route) and a kernel-checked proof (this skill) are
  different evidence classes; name which one you have. Never upgrade a model's prose proof to "verified".
- An unreviewed benchmark claim is a pointer, not a fact (F1S ④): the OpenAI 2025 episode is the template
  for what a self-graded "gold" is worth before an external grader has looked.

## Checking the numbers in an article or advice (reverse-learned from ai_trader, 2026-11-02)

When a seat fact-checks a speaker's numbers (lot size × point value, stop-loss × loss count, fees), recompute
each figure exactly instead of re-reading it: `#eval ((1:Rat)/100 * 100000 / 100000)` in a UTF-8 file
through `hk_lean leanctl check` returns the exact rational with verdict `CHECKED` (computed, not proved);
the hub Python also has sympy 1.14 / scipy 1.18 for symbolic and numeric work (probed 2026-11-03).
Formulas and default parameters fetched by the free pool (`mtm-api-pool-offload`) are drafts: cite the
source page, then recompute before using them. Sort each claim into fact OK / number corrected /
refuted by backtest / untested / self-report only; a claim with no recomputation or test stays untested.

## Numeric probe: conjecture -> numbers -> Lean lemma -> honest status (2026-11-28)

For an idea about an open problem ("this formula should make it easy"), run four steps and report all four:

1. **Name the exact formula** and what is proved about it, with the source. An idea that turns out to be a
   known equivalent of the conjecture is not a shortcut: say "equivalent, still open".
2. **Numeric probe** (`python C:/ai_workspace/_skill/engines/zeta_probe.py all`, mpmath, CPU, ~3 s, JSON):
   `zeros --n N` finds zeros of `ζ(1/2+it)` by sign changes of Hardy's Z, compares them with Odlyzko's
   table, and checks the count against `N(T)` (all zeros below that height are on the line);
   `ramanujan --alpha a` evaluates both sides of Ramanujan's Möbius formula; `riesz` tabulates the
   Riesz and Hardy–Littlewood sums; `master` checks Ramanujan's master theorem on them; `minus12` shows
   `1+2+3+… → ζ(-1)`. Numbers cover finitely many cases: evidence, never proof.
3. **Lean lemma**: prove the steps Mathlib supports and list the ones it does not.
   `_skill/engines/lean/riemann_zeta_steps.lean` (PROVED, receipt beside it): `ζ(-1) = -1/12`,
   `ζ(0) = -1/2`, `ζ(-2) = 0`, no zero with `Re s ≥ 1`, zeros reflect under `s ↦ 1-s`, every non-trivial
   zero has `0 < Re s < 1`, and `RiemannHypothesis ↔` "every zero in that strip has `Re s = 1/2`".
4. **Status line**: proved / equivalent-and-open / numerically consistent / refuted. Never "nearly proved".

Worked verdict (Ramanujan's formula as a road to the Riemann hypothesis): no shortcut.
`1+2+3+… = -1/12` continued in the exponent is `ζ(s)` itself. Ramanujan's Möbius sum
`P(x) = Σ μ(n)/n·(e^{-x/n²} - 1) = Σ_{k≥1} (-x)^k/(k!·ζ(2k+1))` satisfies, for `αβ = π`,
`√α·P(α²) - √β·P(β²) = -1/(2√β)·Σ_ρ Γ((1-ρ)/2)/ζ'(ρ)·β^ρ` (Hardy–Littlewood 1916, Acta Math. 41;
Titchmarsh §9.8; assumes simple zeros; checked here to 1e-21 with 12 zeros): the right side is the sum
over all non-trivial zeros. The master theorem gives `∫₀^∞ x^{s-1} P(x) dx = Γ(s)/ζ(1-2s)`, whose poles
are the zeros again. `RH ⟺ P(x) = O(x^{-1/4+ε})` (Hardy–Littlewood) and `RH ⟺ Riesz(x) = O(x^{1/4+ε})`
(Riesz 1916, Acta Math. 40; en.wikipedia.org/wiki/Riesz_function, read 2026-11-28): both are open, and
Riesz himself wrote that he could not tell whether the condition makes the hypothesis easier to verify.

## Tactics worth trying first

`decide` (small decidable facts) · `omega` (linear ℕ/ℤ arithmetic) · `norm_num` (numerals) ·
`ring` (commutative ring identities) · `linarith` / `nlinarith [sq_nonneg (x - y)]` (ordered
fields) · `positivity` · `field_simp` · `simp` · `gcongr` · `aesop` · `exact?` (searches Mathlib;
slow, the suggestion arrives in `messages[]`).

## FAMES math-claim gate — proving is not the same as being allowed to claim it

The shared gate rejects recognized proof wording without a matching audited theorem.
This applies where the caller actually invokes the gate; installed configuration alone does
not establish every host's runtime coverage. To satisfy it, run `attest`, copy the exact
corresponding `claim_lines` entry and its `evidence_lines` marker. An arbitrary prose claim
with a valid marker is refused: a proof of `True` does not establish an unrelated assertion.

```
C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe leanctl attest --file proof.lean
# -> claim_lines plus evidence_lines (copy the matching pair without paraphrasing)
```

The gate replays that attestation; a forged path, a flipped sha, or a wrong theorem name is
rejected. Canonical claims retain typed numerals, dependency names and audit cautions. Inspect
the linked source for local definition bodies; names alone do not establish intended meaning.
Attestation and replay schema `/2` requires older proofs to be re-attested. Checker identity
includes executable/DLL hashes and dependency metadata; compiled import bytes and arbitrary
prose equivalence are not attested. If you could not prove it, state it as UNKNOWN.
`evidence_ok` in the
gate is a Lean-proved decision (`Fames.mathOk`) and the running Python is bound to that Lean model
by `C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe conformance`. Full contract: `_lean/README.md` ("fames/" section).

## Cost

Core check 2–3 s; `import Mathlib.Tactic` ~10 s; full `import Mathlib` 16–23 s (import time
dominates, so put several theorems in one file). Keep parallel Mathlib checks to two or three:
each maps several GB of `.olean` files. Default timeout 600 s.

## CITE

`C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_lean.exe leanctl` · `_lean/README.md` · `_lean/tests/test_leanctl.py` (offline verdict tests) ·
`_lean/evidence/selftest.json` (live controls) · Lean v4.34.0 + Mathlib `v4.34.0`
