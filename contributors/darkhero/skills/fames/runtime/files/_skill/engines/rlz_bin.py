"""rlz_bin: make an RLZ Rust port actually usable at runtime, on a fresh clone and on machines without cargo.

Problem (2026-11-30, seat report): rust/*/target/ is gitignored, nothing calls the binary, followers have no cargo.
Pattern (cargo-binstall style): build once on the build host, track the small release exe under <seat>/rust/bin/ with
a sha256 pin in SHA256SUMS, and call it through a verifying shim that falls back to Python.

  python rlz_bin.py status [seat ...] [--json]    baseline table: crates, kind, rs lines, exe, tracked exe, caller
  python rlz_bin.py build <seat> <crate> [--jobs 4]   cargo build --release behind load_grant, then rust/bin + sums
  python rlz_bin.py verify <seat> [crate]         exe sha == SHA256SUMS and source digest current (else STALE); exit 0/1
  python rlz_bin.py cargo <seat> <crate> -- <cargo args>   cargo in the crate with CARGO_TARGET_DIR = the shared build dir
  python rlz_bin.py shim                          print the single-function shim for a seat to paste into its code

SHA256SUMS line (one per exe):  <exe sha256>  <name>.exe  src:<source digest>  rustc:<rustc -V>
Source digest = sha256 over the sorted relative paths + bytes (CRLF folded to LF, so a Windows checkout with autocrlf
does not read STALE) of the crate's Cargo.toml, Cargo.lock (if present) and src/**.
Shim choice: VENDOR (copy the printed function). Seats cannot rely on importing hub engines by path on every machine.
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

HUB = Path("C:/ai_workspace")
SKIP_SEATS = {"_skill", "_delete", "_registry", "_inbox", "_bus", "_drop", "_lean", "_harness", ".git"}
SCAN_SUFFIX = {".py", ".ps1", ".json", ".toml", ".yml", ".yaml"}
SCAN_PRUNE = {"tests", "test", "rust", "target", ".git", "node_modules", "__pycache__", "_delete", ".venv", "venv"}
SCAN_MAX_BYTES = 2_000_000
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TARGET_REF = {".py", ".ps1", ".json", ".toml", ".yml", ".yaml", ".rs", ".bat", ".cmd", ".sh", ".md", ".txt"}
TARGET_PRUNE = {"target", ".git", "node_modules", "__pycache__", "_delete", ".venv", "venv"}


def shared_target_dir() -> Path:
    """Build output is an intermediate: every crate of every cwd builds into this one dir (shared dependencies too)."""
    return Path(os.environ.get("RLZ_TARGET_DIR") or tempfile.gettempdir()) / "rlz-target"


@contextmanager
def _build_lock(timeout: float = 3600.0):
    """One exclusive file lock around cargo build + copy to rust/bin + SHA256SUMS (two cwds can share a bin name)."""
    lp = shared_target_dir().parent / "rlz-target.build.lock"
    lp.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lp, "a+b")
    got = False
    try:
        end = time.time() + timeout
        while True:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.time() > end:
                    raise TimeoutError(f"build lock {lp} busy for {timeout:.0f}s")
                time.sleep(0.5)
        yield
    finally:
        if got:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


# ---------------------------------------------------------------- digests / sums

def _sha_file(p) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def source_digest(crate_dir) -> str:
    """sha256 over sorted rel paths + bytes of Cargo.toml, Cargo.lock (if any) and src/** (CRLF folded to LF)."""
    root = Path(crate_dir)
    files = []
    for name in ("Cargo.toml", "Cargo.lock"):
        if (root / name).is_file():
            files.append(name)
    src = root / "src"
    if src.is_dir():
        for p in src.rglob("*"):
            if p.is_file():
                files.append(p.relative_to(root).as_posix())
    h = hashlib.sha256()
    for rel in sorted(files):
        data = (root / rel).read_bytes().replace(b"\r\n", b"\n")
        h.update(rel.encode("utf-8") + b"\0" + str(len(data)).encode() + b"\0" + data)
    return h.hexdigest()


def sums_path(seat_root) -> Path:
    return Path(seat_root) / "rust" / "bin" / "SHA256SUMS"


def read_sums(seat_root) -> dict:
    """{exe name: {"sha":..., "src":..., "rustc":...}}; missing file = {}."""
    out = {}
    try:
        text = sums_path(seat_root).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 2 or line.startswith("#"):
            continue
        rec = {"sha": parts[0].lower(), "src": "", "rustc": ""}
        rest = line.split(None, 2)[2] if len(parts) > 2 else ""
        m = re.search(r"src:(\S+)", rest)
        if m:
            rec["src"] = m.group(1)
        m = re.search(r"rustc:(.*)$", rest)
        if m:
            rec["rustc"] = m.group(1).strip()
        out[parts[1]] = rec
    return out


def write_sums(seat_root, recs: dict) -> None:
    p = sums_path(seat_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{r['sha']}  {n}  src:{r['src']}  rustc:{r['rustc']}" for n, r in sorted(recs.items())]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


# ---------------------------------------------------------------- crate discovery

def _toml(path) -> dict:
    try:
        import tomllib
        with open(path, "rb") as f:
            return tomllib.load(f)
    except Exception:
        return {}


def crate_info(crate_dir) -> dict:
    d = Path(crate_dir)
    t = _toml(d / "Cargo.toml")
    pkg = (t.get("package") or {}).get("name") or d.name
    bins = [b.get("name") for b in t.get("bin", []) if b.get("name")]
    has_main = (d / "src" / "main.rs").is_file()
    bin_dir = d / "src" / "bin"
    if bin_dir.is_dir():
        bins += [p.stem for p in bin_dir.glob("*.rs") if p.stem not in bins]
    if has_main and pkg not in bins:
        bins.insert(0, pkg)
    kind = "bin" if bins else "lib"
    if bins and (d / "src" / "lib.rs").is_file():
        kind = "bin+lib"
    rs = 0
    for p in d.rglob("*.rs"):
        if "target" in p.relative_to(d).parts:
            continue
        try:
            rs += len(p.read_bytes().splitlines())
        except OSError:
            pass
    return {"dir": d.name, "package": pkg, "bins": bins, "kind": kind, "rs_lines": rs}


def seats_with_rust(only=None) -> list:
    names = list(only) if only else sorted(p.name for p in HUB.iterdir() if p.is_dir())
    out = []
    for n in names:
        if n in SKIP_SEATS:
            continue
        r = HUB / n / "rust"
        if r.is_dir() and any((c / "Cargo.toml").is_file() for c in r.iterdir() if c.is_dir() and c.name not in ("target", "bin")):
            out.append(n)
    return out


def _git_tracked_exes(seat_root) -> set:
    try:
        r = subprocess.run(["git", "-C", str(seat_root), "ls-files", "*.exe"], capture_output=True, text=True,
                           timeout=60, creationflags=NOWIN)
        return {l.strip().replace("\\", "/") for l in r.stdout.splitlines() if l.strip()}
    except Exception:
        return set()


def _scan_files(seat_root):
    for dp, dns, fns in os.walk(seat_root):
        dns[:] = [d for d in dns if d not in SCAN_PRUNE]
        for fn in fns:
            if Path(fn).suffix.lower() not in SCAN_SUFFIX:
                continue
            if fn.startswith("test_") or fn.endswith("_test.py") or fn == "conftest.py":
                continue
            p = os.path.join(dp, fn)
            try:
                if os.path.getsize(p) > SCAN_MAX_BYTES:
                    continue
            except OSError:
                continue
            yield p


def find_callers(seat_root, infos: list) -> dict:
    """{crate dir name: 'relpath:line' of first production hit or ''}. A hit names rust/<dir>, <bin>.exe or
    release/<bin> (a bare word like 'matcher' is not a hit: it is a common identifier)."""
    pats = {}
    for i in infos:
        alts = [r"rust[/\\]+" + re.escape(i["dir"]) + r"\b"]
        for b in set(i["bins"] + [i["package"]]):
            alts.append(re.escape(b) + r"\.exe")
            alts.append(r"release[/\\]+" + re.escape(b) + r"\b")
            alts.append(r"rust[/\\]+bin[/\\]+" + re.escape(b) + r"\b")
        pats[i["dir"]] = re.compile("|".join(alts))
    hits = {i["dir"]: "" for i in infos}
    for p in _scan_files(seat_root):
        if all(hits.values()):
            break
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                for n, line in enumerate(f, 1):
                    for d, rx in pats.items():
                        if not hits[d] and rx.search(line):
                            hits[d] = f"{os.path.relpath(p, seat_root).replace(os.sep, '/')}:{n}"
        except OSError:
            continue
    return hits


def _dir_mb(d: Path) -> float:
    n = 0
    for dp, _, fns in os.walk(d):
        for fn in fns:
            try:
                n += os.path.getsize(os.path.join(dp, fn))
            except OSError:
                pass
    return round(n / 1048576, 1)


def find_target_refs(seat_root, crate_dirs: list) -> dict:
    """{crate dir name: ['relpath:line', ...]} of files (tests included) that hard-code the crate's local build output:
    rust/<dir>/target/(release|debug) anywhere, or a bare target/(release|debug) inside the crate's own folder."""
    seat_root = Path(seat_root)
    pats = {d: re.compile(r"rust[/\\]+" + re.escape(d) + r"[/\\]+target[/\\]+(?:release|debug)") for d in crate_dirs}
    bare = re.compile(r"target[/\\]+(?:release|debug)")
    out = {d: [] for d in crate_dirs}
    for dp, dns, fns in os.walk(seat_root):
        dns[:] = [d for d in dns if d not in TARGET_PRUNE]
        rel_dp = Path(os.path.relpath(dp, seat_root)).as_posix()
        for fn in fns:
            if Path(fn).suffix.lower() not in TARGET_REF:
                continue
            p = os.path.join(dp, fn)
            try:
                if os.path.getsize(p) > SCAN_MAX_BYTES:
                    continue
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    for n, line in enumerate(f, 1):
                        if "target" not in line:
                            continue
                        for d, rx in pats.items():
                            inside = rel_dp == f"rust/{d}" or rel_dp.startswith(f"rust/{d}/")
                            if rx.search(line) or (inside and bare.search(line)):
                                out[d].append(f"{Path(rel_dp, fn).as_posix().removeprefix('./')}:{n}")
            except OSError:
                continue
    return out


def status(seats=None) -> dict:
    rows = []
    for seat in seats_with_rust(seats):
        root = HUB / seat
        crates = sorted(c for c in (root / "rust").iterdir()
                        if c.is_dir() and c.name not in ("target", "bin") and (c / "Cargo.toml").is_file())
        infos = [crate_info(c) for c in crates]
        tracked = _git_tracked_exes(root)
        callers = find_callers(root, infos)
        trefs = find_target_refs(root, [c.name for c in crates])
        for i, c in zip(infos, crates):
            rel = f"rust/{c.name}"
            exes = sorted((c / "target" / "release").glob("*.exe")) if (c / "target" / "release").is_dir() else []
            tr = sorted(t for t in tracked if t.startswith("rust/") and (t.split("/")[-1][:-4] in i["bins"] + [i["package"]]
                                                                      or t.startswith(rel + "/")))
            rows.append({"seat": seat, "crate": i["dir"], "kind": i["kind"], "rs_lines": i["rs_lines"],
                         "built_exe": bool(exes), "tracked_exe": bool(tr), "tracked": tr,
                         "caller": callers.get(i["dir"], ""),
                         "target_mb": _dir_mb(c / "target") if (c / "target").is_dir() else 0,
                         "target_refs": len(trefs.get(c.name, [])), "target_ref_list": trefs.get(c.name, [])[:3]})
    bins = [r for r in rows if r["kind"].startswith("bin")]
    tot = {"crates": len(rows), "bin_crates": len(bins),
           "with_caller": sum(1 for r in rows if r["caller"]),
           "with_tracked_exe": sum(1 for r in rows if r["tracked_exe"]),
           "bin_with_both": sum(1 for r in bins if r["caller"] and r["tracked_exe"])}
    tot["target_mb"] = round(sum(r["target_mb"] for r in rows), 1)
    tot["both_share_of_bins"] = round(tot["bin_with_both"] / len(bins), 3) if bins else 0.0
    return {"rows": rows, "totals": tot}


def _print_status(d: dict) -> None:
    print(f"{'seat':14} {'crate':22} {'kind':8} {'rs':>6} {'built':5} {'tracked':7} {'tgt_mb':>7} {'refs':>4} caller")
    for r in d["rows"]:
        print(f"{r['seat']:14} {r['crate']:22} {r['kind']:8} {r['rs_lines']:>6} {'yes' if r['built_exe'] else 'no':5} "
              f"{'yes' if r['tracked_exe'] else 'no':7} {r['target_mb']:>7} {r['target_refs']:>4} {r['caller'] or '-'}")
    t = d["totals"]
    print(f"TOTAL crates={t['crates']} bin_crates={t['bin_crates']} with_caller={t['with_caller']} "
          f"with_tracked_exe={t['with_tracked_exe']} bin_with_both={t['bin_with_both']} "
          f"({t['both_share_of_bins']:.0%} of bin crates) target_mb={t['target_mb']}")


# ---------------------------------------------------------------- verify

def verify(seat_root, crate=None) -> list:
    """[(exe name, state, detail)]; state OK | MISSING | MISMATCH | STALE | UNLISTED."""
    root = Path(seat_root)
    sums = read_sums(root)
    out = []
    if crate:
        names = [crate if crate.endswith(".exe") else crate + ".exe"]
    else:
        names = sorted(sums)
    for n in names:
        rec = sums.get(n)
        exe = root / "rust" / "bin" / n
        if rec is None:
            out.append((n, "UNLISTED", "no SHA256SUMS line"))
            continue
        if not exe.is_file():
            out.append((n, "MISSING", str(exe)))
            continue
        if _sha_file(exe) != rec["sha"]:
            out.append((n, "MISMATCH", "exe sha256 differs from SHA256SUMS"))
            continue
        cdir = _crate_dir_for(root, n[:-4])
        if cdir is None:
            out.append((n, "STALE", "no crate dir found to digest"))
        elif source_digest(cdir) != rec["src"]:
            out.append((n, "STALE", "source digest differs: rebuild with rlz_bin.py build"))
        else:
            out.append((n, "OK", rec["rustc"]))
    return out


def _crate_dir_for(root: Path, exe_stem: str):
    r = root / "rust"
    if (r / exe_stem / "Cargo.toml").is_file():
        return r / exe_stem
    for c in sorted(r.iterdir()) if r.is_dir() else []:
        if c.is_dir() and c.name not in ("target", "bin") and (c / "Cargo.toml").is_file():
            i = crate_info(c)
            if exe_stem in i["bins"] + [i["package"]]:
                return c
    return None


# ---------------------------------------------------------------- build

def _remap_flags(seat_root: Path) -> str:
    cargo_home = os.environ.get("CARGO_HOME") or str(Path.home() / ".cargo")
    rustup_home = os.environ.get("RUSTUP_HOME") or str(Path.home() / ".rustup")
    flags = []
    for src, dst in ((str(seat_root), "/seat"), (cargo_home, "/cargo"), (rustup_home, "/rustup")):
        for form in {src, src.replace("\\", "/"), src.replace("/", "\\")}:
            flags.append(f"--remap-path-prefix={form}={dst}")
    if os.name == "nt":
        # MSVC link.exe stamps the build time into the PE header; /Brepro makes two builds of one source byte-identical
        # (measured 2026-11-30 on ai_wallpaper/projector_math: sha256 differed without it, equal with it).
        flags.append("-Clink-arg=/Brepro")
    return " ".join(flags)


def _ensure_not_ignored(seat_root: Path) -> list:
    """Add !rust/bin exceptions to the seat .gitignore only if git says rust/bin/x.exe is ignored."""
    changes = []
    probe = "rust/bin/_probe.exe"

    def ignored() -> bool:
        r = subprocess.run(["git", "-C", str(seat_root), "check-ignore", "-q", probe], creationflags=NOWIN)
        return r.returncode == 0

    if not ignored():
        return changes
    gi = seat_root / ".gitignore"
    text = gi.read_text(encoding="utf-8") if gi.is_file() else ""
    add = "\n# rlz_bin: tracked prebuilt Rust exes + SHA256SUMS\n!rust/bin/\n!rust/bin/*\n"
    gi.write_text(text + ("" if text.endswith("\n") or not text else "\n") + add, encoding="utf-8", newline="\n")
    changes.append(f"{gi}: appended !rust/bin/ and !rust/bin/*")
    if ignored():
        changes.append("WARNING: rust/bin still ignored (an ignored parent directory?)")
    return changes


def build(seat: str, crate: str, jobs: int = 4) -> int:
    root = HUB / seat
    cdir = root / "rust" / crate
    if not (cdir / "Cargo.toml").is_file():
        print(f"no crate {cdir}")
        return 1
    info = crate_info(cdir)
    if not info["bins"]:
        print(f"{crate} is a lib crate (no bin target): nothing to ship as an exe")
        return 1
    with _build_lock():
        return _build_locked(seat, root, cdir, info, jobs)


def _build_locked(seat: str, root: Path, cdir: Path, info: dict, jobs: int) -> int:
    import shutil
    shared = shared_target_dir()
    env = dict(os.environ)
    env["RUSTFLAGS"] = (env.get("RUSTFLAGS", "") + " " + _remap_flags(root)).strip()
    import load_grant_client  # noqa: PLC0415
    cmd = load_grant_client.run_argv(f"{seat}/rlz", 40, ["cargo", "build", "--release", "-j", str(jobs), "--target-dir", str(shared)], 3300)
    r = subprocess.run(cmd, cwd=str(cdir), env=env, creationflags=NOWIN)
    if r.returncode == 2:
        print("load gate did NOT grant (exit 2): not building, not bypassing")
        return 2
    if r.returncode != 0:
        print(f"cargo build failed rc={r.returncode}")
        return r.returncode
    rustc = subprocess.run(["rustc", "-V"], capture_output=True, text=True, creationflags=NOWIN).stdout.strip()
    digest = source_digest(cdir)
    bindir = root / "rust" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    recs = read_sums(root)
    for b in info["bins"]:
        src = shared / "release" / f"{b}.exe"
        if not src.is_file():
            print(f"missing built exe {src}")
            return 1
        dst = bindir / f"{b}.exe"
        shutil.copyfile(src, dst)
        recs[dst.name] = {"sha": _sha_file(dst), "src": digest, "rustc": rustc}
    write_sums(root, recs)
    for c in _ensure_not_ignored(root):
        print(c)
    for b in info["bins"]:
        print(f"built {bindir / (b + '.exe')} ({(bindir / (b + '.exe')).stat().st_size} bytes)")
    return 0


def cargo_pass(seat: str, crate: str, args: list) -> int:
    """cargo <args> in the crate with CARGO_TARGET_DIR = shared dir for the child only; returns cargo's exit code."""
    cdir = HUB / seat / "rust" / crate
    if not (cdir / "Cargo.toml").is_file():
        print(f"no crate {cdir}")
        return 1
    env = dict(os.environ)
    env["CARGO_TARGET_DIR"] = str(shared_target_dir())
    r = subprocess.run(["cargo"] + list(args), cwd=str(cdir), env=env, creationflags=NOWIN, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    print(r.stdout or "", end="")   # a no-window child does not reliably inherit our std handles: relay its output
    return r.returncode


# ---------------------------------------------------------------- runtime shim (vendor this function)

def run(seat_root, crate, args, input_bytes=None, timeout=60, _ok={}):
    """Run <seat_root>/rust/bin/<crate>.exe if its sha256 matches SHA256SUMS, else return None (caller uses Python)."""
    import hashlib
    import os
    import subprocess
    try:
        exe = os.path.join(str(seat_root), "rust", "bin", crate + ".exe")
        st = os.stat(exe)
        key = (exe, st.st_mtime_ns, st.st_size)
        if key not in _ok:
            want = None
            with open(os.path.join(os.path.dirname(exe), "SHA256SUMS"), encoding="utf-8") as f:
                for line in f:
                    p = line.split()
                    if len(p) >= 2 and p[1] == crate + ".exe":
                        want = p[0].lower()
            h = hashlib.sha256()
            with open(exe, "rb") as f:
                h.update(f.read())
            _ok[key] = want is not None and h.hexdigest() == want
        if not _ok[key]:
            return None
        return subprocess.run([exe] + [str(a) for a in args], input=input_bytes, capture_output=True,
                              timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def shim_source() -> str:
    return inspect.getsource(run)


# ---------------------------------------------------------------- cli

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("seats", nargs="*")
    s.add_argument("--json", action="store_true")
    b = sub.add_parser("build")
    b.add_argument("seat")
    b.add_argument("crate")
    b.add_argument("--jobs", type=int, default=4)
    v = sub.add_parser("verify")
    v.add_argument("seat")
    v.add_argument("crate", nargs="?")
    c = sub.add_parser("cargo")
    c.add_argument("seat")
    c.add_argument("crate")
    c.add_argument("cargo_args", nargs=argparse.REMAINDER)
    sub.add_parser("shim")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        d = status(a.seats or None)
        if a.json:
            print(json.dumps(d, ensure_ascii=False, indent=1))
        else:
            _print_status(d)
        return 0
    if a.cmd == "build":
        return build(a.seat, a.crate, a.jobs)
    if a.cmd == "verify":
        res = verify(HUB / a.seat, a.crate)
        for n, st, det in res:
            print(f"{st:9} {n} {det}")
        if not res:
            print("nothing listed in SHA256SUMS")
        return 0 if res and all(st == "OK" for _, st, _ in res) else 1
    if a.cmd == "cargo":
        ca = a.cargo_args[1:] if a.cargo_args[:1] == ["--"] else a.cargo_args
        return cargo_pass(a.seat, a.crate, ca)
    if a.cmd == "shim":
        print(shim_source())
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
