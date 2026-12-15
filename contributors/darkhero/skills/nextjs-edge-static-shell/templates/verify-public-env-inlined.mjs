#!/usr/bin/env node
// Post-build gate: NEXT_PUBLIC_* values must be compiled into client chunks.
// Usage: node verify-public-env-inlined.mjs <chunkDir> <VALUE> [<VALUE> ...]
// Pass the public values (never secrets) read from your wrangler vars; exit 1 if any is absent.
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";

const [chunkDir, ...values] = process.argv.slice(2);
if (!chunkDir || !values.length) throw new Error("usage: <chunkDir> <value...>");
const bodies = readdirSync(chunkDir, { recursive: true })
  .map(String)
  .filter((n) => n.endsWith(".js"))
  .map((n) => readFileSync(join(chunkDir, n), "utf8"));
const missing = values.filter((v) => !bodies.some((b) => b.includes(v)));
if (missing.length) {
  console.error(`public_env_not_inlined: ${missing.length} value(s) absent from ${bodies.length} chunks`);
  process.exit(1);
}
console.log(JSON.stringify({ ok: true, chunks: bodies.length, checked: values.length }));
