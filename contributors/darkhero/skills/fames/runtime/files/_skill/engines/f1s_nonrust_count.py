"""f1s_nonrust_count.py -- yin/yang metric for the operator's 2026-11-25 goal:
"ai_darkhero and F1S code and data all Lean+Rust, the rest of the junk removed".

Prints one line `nonrust_lines <N> files <M>`: lines of Python/PowerShell/JS/shell source still living
in ai_darkhero and _skill/engines (Rust .rs and Lean .lean are not counted; _delete/, node_modules,
.venv, .git, target, __pycache__ are skipped).  Lower is better.  Moving junk to _delete/ lowers it
too, which is intended; the pair's verifier runs the seat tests first, so a move that breaks a
reader is a REJECT.
"""
import os
import sys

ROOTS = [r"C:\ai_workspace\ai_darkhero", r"C:\ai_workspace\_skill\engines"]
SKIP = {"_delete", "node_modules", ".venv", "venv", "site-packages", ".git", "__pycache__", "target", "dist", ".next",
        # fleet-synced skill mirrors and git worktrees (copies of the seat): hub-owned, not the seat's own code
        ".claude", ".cursor", ".agents"}
EXT = (".py", ".ps1", ".js", ".sh")


def count(roots=ROOTS, ext=EXT):
    lines = files = 0
    for root in roots:
        for d, ds, fs in os.walk(root):
            # third-party trees are not the seat's code: any virtualenv (pyvenv.cfg) is skipped whatever its name
            ds[:] = [x for x in ds if x not in SKIP and not x.endswith(".MIGRATED-bak")
                     and not os.path.isfile(os.path.join(d, x, "pyvenv.cfg"))
                     # a Chrome/Edge user-data dir (has `Local State`) is a browser profile, not code (ai_career
                     # runtime/chrome-cdp-ud: 8781 lines of extension JS beside cookies; never touched)
                     and not os.path.isfile(os.path.join(d, x, "Local State"))
                     # junctions/symlinks point at other trees (ai_career runtime/chrome-ud-junction = Chrome profile)
                     and not os.path.islink(os.path.join(d, x)) and not getattr(os.path, "isjunction", lambda _: False)(os.path.join(d, x))]
            for f in fs:
                if f.endswith(ext):
                    try:
                        with open(os.path.join(d, f), encoding="utf-8", errors="ignore") as fh:
                            lines += sum(1 for _ in fh)
                        files += 1
                    except OSError:
                        pass
    return lines, files


def share(roots=ROOTS):
    """RLZ metric (operator 2026-11-27): deleting junk lowers nonrust_lines but ports nothing, so the rust-lean
    pairs are judged on the Rust share instead -- higher is better, and only new .rs lines (or retired Python
    whose job moved to Rust) raise it."""
    n, _ = count(roots)
    rs, rsf = count(roots, (".rs",))
    return (100.0 * rs / (rs + n) if rs + n else 0.0), rs, n


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--share"]:
        pct, rs, n = share(args[1:] or ROOTS)
        print(f"rust_share {pct:.2f} rs_lines {rs} nonrust_lines {n}")
    else:
        n, m = count(args or ROOTS)
        print(f"nonrust_lines {n} files {m}")
