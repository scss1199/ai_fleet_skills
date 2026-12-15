#!/usr/bin/env node
/** Fail CI/ship if UI strings contain simplified-only Han chars (glyph differs in zh-TW). */
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(import.meta.dirname, "..");
const SCAN_DIRS = ["src/app", "src/components"];

/** Simplified glyph only — traditional uses a different character. */
const SIMPLIFIED_ONLY =
  "这个为时会过发对经现门国产学实划线当选还没击开间动顶写读换层双测际构产费权压释仅扫误债叠块热纯无总设规计认码录显汇汉云灵东万与专业丛丝两严丧丰临丽举乐习乡书买乱争于亏亩亲亿从仓仪们价众优伙会伞伟传伤伦伪体余佣来侧促俗俱倖备复达";

function walk(p, out = []) {
  if (!fs.existsSync(p)) return out;
  const st = fs.statSync(p);
  if (st.isFile() && /\.(tsx?|jsx?)$/.test(p)) {
    out.push(p);
    return out;
  }
  if (!st.isDirectory()) return out;
  for (const name of fs.readdirSync(p)) {
    if (name === "node_modules") continue;
    walk(path.join(p, name), out);
  }
  return out;
}

const files = [];
for (const rel of SCAN_DIRS) {
  walk(path.join(ROOT, rel), files);
}

const violations = [];
for (const file of files) {
  const text = fs.readFileSync(file, "utf8");
  const found = [...new Set([...text].filter((c) => SIMPLIFIED_ONLY.includes(c)))];
  if (found.length) {
    violations.push({ file: path.relative(ROOT, file), chars: found.join("") });
  }
}

if (violations.length) {
  console.error("verify-no-simplified-chinese: FAIL");
  for (const v of violations) {
    console.error(`  ${v.file}: ${v.chars}`);
  }
  process.exit(1);
}
console.log("verify-no-simplified-chinese: OK");
