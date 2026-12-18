---
name: ts-engine-node-harness
description: >-
  Test exported TypeScript functions of a Next.js web/lib from Python/unittest by running them under plain node
  (no build, no jest) inside a throwaway fixture tree. Use when a seat keeps business or pricing logic in
  web/lib/*.ts and needs fast, deterministic regression tests, or a Lean/oracle conformance check against the real
  code. Reverse-learned from the retired ai_search seat.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
---

# ts-engine-node-harness

## Idea
Node 22+ can import `.ts` directly (type stripping). Two tiny files make `web/lib` callable from Python:
- `scripts/ts_loader.mjs`: `registerHooks` resolver that appends `.ts` to extensionless relative imports
  (`./tw-promo-calc` -> `./tw-promo-calc.ts`).
- `scripts/run_ts.mjs`: reads `{"calls":[{mod,fn,args}]}` on stdin, imports `<lib>/<mod>`, calls `fn(...args)`,
  prints `[{ok,value}|{ok:false,error}]`. NaN/Infinity round-trip as `"__NaN__"` / `"__Infinity__"` strings.
  The lib directory comes from env `TS_LIB_DIR` (default `../web/lib` relative to the script).

Launch: `node --import <ts_loader.mjs URL> run_ts.mjs` with **cwd = a fixture `web/` dir**. Engines that read
`process.cwd()/../config` and `../data` then see only fixtures. Python helper `make_tree(...)` writes
`base/web`, `base/config/*.json`, `base/data/...` into `tempfile.mkdtemp` and returns `base/web`;
`call_ts(calls, cwd)` runs the subprocess (stdin JSON, `creationflags=0x08000000` on Windows so no console window,
timeout 120 s).

## Test recipe
1. One wrapper per function (`effective(listing)`, `compare(listings)`), assert `out["ok"]`.
2. Write the bug case first (negative discount raising a price, number mismatch matching, cliff at the allowance).
3. Run before and after the fix; the new test must fail on the old code.
4. For a Lean binding: evaluate the Lean `table` and the real engine on the same grid, compare cell by cell, write
   a hash-bound receipt, and ship a `--prove-detection` control that seeds one mismatch and must exit 1.
5. Heavy checks (Lean) go through `tray.exe load-grant run --owner <seat>/<job> --step 40 -- <cmd>`.

## Pitfalls
- Keep fixture config minimal but schema-true; a missing key throws inside the engine and reads as a logic bug.
- Do not let tests read real `config/`/`data/`; the tree is the isolation.
- Windows: always absolute paths and `pathToFileURL` for `--import`.
