// Call exported functions of a TS lib dir from plain node.
// stdin: {"calls":[{mod,fn,args}]}; stdout: JSON results. Lib dir: env TS_LIB_DIR (default ../web/lib).
// Launch: node --import <ts_loader.mjs URL> run_ts.mjs   (process cwd decides which config/ and data/ engines read)
import path from "node:path";
import { pathToFileURL } from "node:url";

const LIB = process.env.TS_LIB_DIR
  ? path.resolve(process.env.TS_LIB_DIR)
  : path.resolve(import.meta.dirname, "..", "web", "lib");
const text = await new Promise((resolve) => {
  let s = "";
  process.stdin.setEncoding("utf8");
  process.stdin.on("data", (d) => (s += d)).on("end", () => resolve(s));
});
const input = JSON.parse(text, (_k, v) => (v === "__NaN__" ? NaN : v === "__Infinity__" ? Infinity : v));
const out = [];
for (const c of input.calls) {
  try {
    const m = await import(pathToFileURL(path.join(LIB, c.mod)).href);
    out.push({ ok: true, value: m[c.fn](...c.args) });
  } catch (e) {
    out.push({ ok: false, error: String(e) });
  }
}
process.stdout.write(
  JSON.stringify(out, (_k, v) => (typeof v === "number" && !Number.isFinite(v) ? `__${v}__` : v)),
);
