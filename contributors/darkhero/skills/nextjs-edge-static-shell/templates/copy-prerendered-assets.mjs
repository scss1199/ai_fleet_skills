#!/usr/bin/env node

import {
  copyFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const nextApp = join(root, ".next", "server", "app");
const assets = join(root, ".open-next", "assets");
const manifestPath = join(root, ".next", "prerender-manifest.json");
const outputManifestPath = join(assets, "_worker-boundary-prerendered.json");

if (!existsSync(manifestPath)) throw new Error("next_prerender_manifest_missing");
if (!existsSync(assets)) throw new Error("opennext_assets_missing");

const manifest = JSON.parse(readFileSync(manifestPath, "utf8"));
const copied = [];
const missing = [];

for (const route of Object.keys(manifest.routes ?? {}).sort()) {
  const relativeBase = route === "/" ? "index" : route.replace(/^\//, "");
  const routeFiles = {};

  for (const extension of ["html", "rsc"]) {
    const source = join(nextApp, `${relativeBase}.${extension}`);
    const destination = join(assets, `${relativeBase}.${extension}`);
    if (!existsSync(source)) {
      missing.push(`${route}:${extension}`);
      continue;
    }
    mkdirSync(dirname(destination), { recursive: true });
    copyFileSync(source, destination);
    routeFiles[extension] = `${relativeBase}.${extension}`.replaceAll("\\", "/");
  }

  if (routeFiles.html && routeFiles.rsc) copied.push({ route, ...routeFiles });
}

if (missing.length) {
  throw new Error(`prerendered_navigation_assets_missing:${missing.join(",")}`);
}

const output = {
  schemaVersion: 1,
  generatedFrom: ".next/prerender-manifest.json",
  routes: copied,
};
writeFileSync(outputManifestPath, `${JSON.stringify(output, null, 2)}\n`);
console.log(JSON.stringify({ prerenderedNavigationAssets: "copied", routes: copied.length }));
