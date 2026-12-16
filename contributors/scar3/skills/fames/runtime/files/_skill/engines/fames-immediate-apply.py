#!/usr/bin/env python3
"""Apply a verified canonical FAMES update; never claim live-session activation."""
from __future__ import annotations
import argparse
import contextlib
import datetime
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[2]
# Re-apply is skipped while nothing it reads or writes changed (stat signature, tick_sig.py) and the last full pass
# is younger than this; a change metadata cannot see is therefore repaired within the hour, not never.
SKIP_TTL_S = 3600
_LAST_TARGETS: list = []


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _apply(workspace):
    workspace = Path(workspace)
    engines = workspace / "_skill/engines"
    package = workspace / "_skill/fleet-skills/fames"
    verifier = load("fames_apply_verifier", package / "scripts/fames_fleet.py")
    checked = verifier.verify_package(package)
    if checked.get("ok") is not True:
        return {"ok": False, "state": "UNKNOWN", "reason": "package_verification_failed"}
    phase_proof = ensure_conformance(workspace)
    if phase_proof.get("ok") is not True:
        return {"ok": False, "state": "UNKNOWN", "reason": "local_phase_conformance_unavailable", "phase_proof": phase_proof}
    # Capture mechanical output locally; never inject the fleet inventory into context.
    with contextlib.redirect_stdout(io.StringIO()):
        skills = load("fames_apply_skills", engines / "fleet-skill-sync.py")
        if Path(skills.HUB).resolve() != workspace.resolve():
            return {"ok": False, "state": "UNKNOWN", "reason": "configured_workspace_mismatch"}
        # Use the shared discovery inventory, but the preservation-aware package
        # installer. Generic skill sync can remove physical duplicate directories.
        roots = [Path(root) for root in skills._named_deploy_roots()]
        targets = list(dict.fromkeys(root.joinpath(*surface["path"], "fames")
                       for root in roots for surface in skills.AGENT_SURFACES))
        if not targets:
            return {"ok": False, "state": "UNKNOWN", "reason": "no_destination_evidence"}
        _LAST_TARGETS[:] = [str(t) for t in targets]
        failures = []
        for target in targets:
            try:
                target.resolve().relative_to(workspace.resolve())
                verifier._copy_package(package, target)
            except (OSError, ValueError):
                failures.append(str(target))
                continue
            readback = verifier.verify_package(target)
            if readback.get("ok") is not True or readback.get("package_sha") != checked.get("package_sha"):
                failures.append(str(target))
        if failures:
            return {"ok": False, "state": "UNKNOWN", "reason": "destination_package_mismatch", "failed_targets": failures}
        # Skill selection checks canonical body hashes; installation must refresh
        # the local index before the next task can resolve the new generation.
        skills.cmd_registry()
        hooks = load("fames_apply_hooks", engines / "sync-cursor-hooks.py")
        if Path(hooks.COMMON).resolve() != workspace.resolve():
            return {"ok": False, "state": "UNKNOWN", "reason": "configured_hook_workspace_mismatch"}
        if hooks.main(["--fames-only"]) != 0:
            return {"ok": False, "state": "UNKNOWN", "reason": "hook_readback_failed"}
    hook_receipt = json.loads((workspace / "_registry/cursor-hooks-sync.json").read_text(encoding="utf-8"))
    # Package may have changed during deployment. Never seal mixed revisions.
    final = verifier.verify_package(package)
    stable = final.get("ok") is True and final.get("package_sha") == checked.get("package_sha")
    ok = stable and hook_receipt.get("configuration_read_back") is True
    receipt = {
        "schema": 1, "generated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "ok": ok, "state": "PASS" if ok else "UNKNOWN", "scope": "local_package_and_hook_configuration",
        "package_sha": checked.get("package_sha"), "version": checked.get("version"),
        "deployed_roots": len(roots), "hook_receipt": str(workspace / "_registry/cursor-hooks-sync.json"),
        "verified_destinations": len(targets),
        "runtime_activation": "UNKNOWN_UNTIL_ACTUAL_LIFECYCLE_RECEIPT",
        "unsupported_surfaces_and_cwds": "UNKNOWN", "model_api_calls": 0,
        "new_resident_processes": 0, "restarts": 0,
        "phase_conformance": phase_proof,
    }
    return receipt


def ensure_conformance(workspace):
    """Recheck locally only when a bound dependency changed; no remote proof reuse."""
    root = workspace / "_lean/fames"
    path = workspace / "_registry/fames-phase-conformance.json"
    try:
        phases = load("fames_apply_phase_contract", root / "phase_contract.py")
        gate = load("fames_apply_lean_gate", root / "lean_gate.py")
        if gate.checker_now() is None:
            if os.name != "nt":
                return {"ok": False, "state": "UNKNOWN", "reason": "no_supported_lean_bootstrap_adapter"}
            # Existing managed installer verifies the official release digest,
            # retains downloads, and changes neither PATH nor environment.
            installer = root.parent / "install_lean.py"
            installed = subprocess.run([sys.executable, "-B", str(installer), "--version", "v4.34.0"],
                capture_output=True, timeout=600, creationflags=0x08000000)
            if installed.returncode != 0 or gate.checker_now() is None:
                return {"ok": False, "state": "UNKNOWN", "reason": "lean_bootstrap_incomplete"}
        try:
            phases._conformance(path)
            phase_current = True
        except (OSError, ValueError, KeyError, TypeError):
            phase_current = False
        if not phase_current:
            target = workspace / "_registry/fames-phase-history" / (uuid.uuid4().hex + ".json")
            target.parent.mkdir(parents=True, exist_ok=True)
            command = [sys.executable, "-B", str(root / "phase_conformance.py"), "--producer",
                       str(workspace / "_harness/runtime/fames_phase_runtime.py"), "--out", str(target)]
            for name in ("fames_session_harness.py", "local_skill_router.py",
                         "jev_skill_advisor.py", "jev_phase_advisor.py"):
                command.extend(["--bind", str(workspace / "_harness/runtime" / name)])
            result = subprocess.run(command, capture_output=True, timeout=600,
                                    creationflags=0x08000000 if os.name == "nt" else 0)
            if result.returncode != 0:
                return {"ok": False, "state": "UNKNOWN", "reason": "phase_proof_failed", "receipt": str(target)}
            phases._conformance(target)
            data = target.read_bytes()
            staged = path.with_suffix('.tmp')
            staged.write_bytes(data)
            staged.replace(path)
            _spent(target)
        if not gate.binding_status().get("all_bound"):
            result = subprocess.run([sys.executable, "-B", str(root / "conformance.py")],
                capture_output=True, timeout=600, creationflags=0x08000000 if os.name == "nt" else 0)
            if result.returncode != 0 or not gate.binding_status().get("all_bound"):
                return {"ok": False, "state": "UNKNOWN", "reason": "base_conformance_failed"}
        phases._conformance(path)
        recovery = load('fames_apply_recovery_contract', root / 'turn_recovery_contract.py')
        recovery_path = workspace / '_registry/fames-turn-recovery-conformance.json'
        if not recovery.conformance_status(recovery_path).get('ok'):
            target = workspace / '_registry/fames-phase-history' / ('recovery-' + uuid.uuid4().hex + '.json')
            target.parent.mkdir(parents=True, exist_ok=True)
            result = subprocess.run([sys.executable, '-B', str(root / 'turn_recovery_contract.py'), '--out', str(target)],
                capture_output=True, timeout=600, creationflags=0x08000000 if os.name == 'nt' else 0)
            if result.returncode != 0 or not recovery.conformance_status(target).get('ok'):
                return {'ok': False, 'state': 'UNKNOWN', 'reason': 'native_recovery_conformance_failed'}
            if recovery_path.is_file():
                shutil.copy2(recovery_path, target.with_name('recovery-previous.json'))
            shutil.copy2(target, recovery_path)
            _spent(target)
        retire_stale_history(workspace)
        return {"ok": True, "state": "PASS", "receipt": str(path), "reused_phase_proof": phase_current,
                'native_recovery_conformance': str(recovery_path),
                "native_adoption": "UNKNOWN"}
    except Exception as exc:
        return {"ok": False, "state": "UNKNOWN", "reason": type(exc).__name__}


def retire_stale_history(workspace, min_age_s=3600):
    """The engine expires its own proof folders: phase_conformance/turn_recovery keep a retained folder per run and
    the canonical receipts read only the one their proof_receipt/proof_source paths name. Everything else in
    fames-phase-history that is older than min_age_s is removed here (a run in flight is younger)."""
    import time
    hist = (Path(workspace) / "_registry/fames-phase-history").resolve()
    if not hist.is_dir():
        return 0
    live = set()
    for name in ("fames-phase-conformance.json", "fames-turn-recovery-conformance.json"):
        try:
            doc = json.loads((Path(workspace) / "_registry" / name).read_text(encoding="utf-8"))
            for key in ("proof_receipt", "proof_source"):
                ref = Path(doc[key]["path"]).resolve()
                if hist in ref.parents:
                    live.add(ref.relative_to(hist).parts[0])
        except (OSError, ValueError, KeyError, TypeError):
            return 0  # cannot tell what is read: remove nothing
    gone = 0
    for entry in hist.iterdir():
        try:
            if entry.name in live or time.time() - entry.stat().st_mtime < min_age_s:
                continue
            shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
            gone += 1
        except OSError:
            pass
    return gone


def _spent(target):
    """A proof run writes to its own uuid file so two applies never share one; once its bytes are the canonical
    receipt that file is a second copy nobody reads (48 a day went to _delete). A failed run keeps its file: the
    error names it."""
    try:
        Path(target).unlink()
    except OSError:
        pass


def _tick_sig():
    import importlib.util
    spec = importlib.util.spec_from_file_location("tick_sig", Path(__file__).with_name("tick_sig.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stamp_inputs(workspace, targets):
    """(trees, flat dirs, files) whose metadata a full apply reads or writes."""
    import glob
    package = workspace / "_skill/fleet-skills/fames"
    trees = [package, *[Path(t) for t in targets]]
    flat = [workspace / "_lean", workspace / "_lean/fames", workspace / "_lean/state", workspace / "_lean/hubmath",
            workspace / "_harness/runtime", workspace / "_skill/engines"]
    flat += [Path(p) for p in glob.glob(str(workspace / "_lean/toolchains/*/bin"))]
    files = [workspace / "_registry" / n for n in ("fames-phase-conformance.json", "fames-turn-recovery-conformance.json",
                                                     "cursor-hooks-sync.json", "fleet-skills.json",
                                                     "fames-immediate-apply.json")]
    try:
        doc = json.loads((workspace / "_registry/cursor-hooks-sync.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    stack = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("path", "rule_path") and isinstance(value, str):
                    files.append(Path(value))
                else:
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    files.append(Path(os.path.expanduser("~")) / ".claude" / "settings.json")
    return trees, flat, files


def _unchanged_receipt(workspace):
    """The last passing receipt when no input changed since it was written, else None (full apply)."""
    try:
        ts = _tick_sig()
        stamp = ts.load("fames-apply")
        targets = ((stamp or {}).get("payload") or {}).get("targets") or []
        if not stamp or not targets:
            return None, None, None
        trees, flat, files = _stamp_inputs(workspace, targets)
        signature = ts.sig(trees=trees, flat=flat, files=files)
        if not ts.fresh(stamp, signature, SKIP_TTL_S):
            return None, ts, None
        path = workspace / "_registry/fames-immediate-apply.json"
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if receipt.get("ok") is not True:
            return None, ts, None
        return {**receipt, "receipt_path": str(path)}, ts, signature
    except Exception:
        return None, None, None


def apply(workspace=WORKSPACE):
    workspace = Path(workspace).resolve()
    skipped, ts, _ = _unchanged_receipt(workspace)
    if skipped is not None:
        return skipped
    result = _apply_full(workspace)
    if ts is None:
        try:
            ts = _tick_sig()
        except Exception:
            ts = None
    if ts is not None:
        try:
            if result.get("ok") is True and _LAST_TARGETS:
                trees, flat, files = _stamp_inputs(workspace, _LAST_TARGETS)
                ts.save("fames-apply", ts.sig(trees=trees, flat=flat, files=files), {"targets": list(_LAST_TARGETS)})
            else:
                ts.drop("fames-apply")
        except Exception:
            pass
    return result


def _apply_full(workspace=WORKSPACE):
    workspace = Path(workspace).resolve()
    try:
        receipt = _apply(workspace)
    except Exception as exc:
        receipt = {"ok": False, "state": "UNKNOWN", "reason": type(exc).__name__}
    receipt["generated"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        manifest = json.loads((workspace / "_skill/fleet-skills/fames/bundle-manifest.json").read_text(encoding="utf-8"))
        receipt["attempted_package_sha"] = manifest.get("package_sha")
    except (OSError, ValueError):
        receipt["attempted_package_sha"] = None
    receipt.setdefault("runtime_activation", "UNKNOWN_UNTIL_ACTUAL_LIFECYCLE_RECEIPT")
    receipt.setdefault("scope", "local_package_and_hook_configuration")
    path = workspace / "_registry/fames-immediate-apply.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    readback = json.loads(path.read_text(encoding="utf-8"))
    if readback != receipt:
        raise RuntimeError("receipt_readback_failed")
    return {**receipt, "receipt_path": str(path)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.parse_args(argv)
    try:
        result = apply()
    except Exception as exc:
        result = {"ok": False, "state": "UNKNOWN", "reason": type(exc).__name__}
    print(json.dumps(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
