"""Run exported TS functions under plain node inside a throwaway fixture tree (generic, no project paths)."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOADER = HERE / "ts_loader.mjs"
RUNNER = HERE / "run_ts.mjs"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def make_tree(config: dict | None = None, data: dict | None = None) -> Path:
    """config/<name>.json and data/<name>.json fixtures; returns base/web (engines read ../config, ../data)."""
    base = Path(tempfile.mkdtemp(prefix="ts-fx-"))
    (base / "web").mkdir()
    for sub, docs in (("config", config or {}), ("data", data or {})):
        (base / sub).mkdir()
        for name, doc in docs.items():
            (base / sub / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")
    return base / "web"


def call_ts(calls: list[dict], cwd: Path, lib_dir: str | Path) -> list[dict]:
    env = dict(os.environ, TS_LIB_DIR=str(lib_dir))
    proc = subprocess.run(["node", "--import", LOADER.as_uri(), str(RUNNER)],
                          input=json.dumps({"calls": calls}).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          cwd=str(cwd), env=env, timeout=120, creationflags=NO_WINDOW, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace")[-1500:])
    return json.loads(proc.stdout.decode("utf-8"))
