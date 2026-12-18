#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# token-class: ZT
"""rlz_chain.py -- the RLZ relay runs itself: one cwd at a time, the next one starts the moment the last is accepted.

operator 2026-11-27: 「ai_trader 做完就直接交棒 ai_metadata 然後在依序看哪個cwd沒有在忙就優先處理」 and then
「建立新的事件通知/物理時間通知機制 讓你能夠自動排程cwd的RLZ過程」. Until now the curator chat waited on each order with
a background poller and handed the baton by hand. `tick` does that at zero model cost:

  event   f1s_event_watch.py route `rlz` fires `tick` when any _registry/curator-orders/*.json changes (an answer,
          a claim), so an answered step is judged within seconds;
  clock   the same route also fires every TICK_EVERY_S (physical time) for what no file shows: a step nobody claimed,
          a step whose owner went silent.

One tick, under a lock, idempotent:
  1. current step = first seat in the chain that is not accepted/skipped.
  2. not started -> measure rs_lines (f1s_nonrust_count.py --share), close that seat's older open RLZ orders as
     superseded, issue the complete RLZ prompt as a curator order. The order file change wakes the seat's idle main
     chat (f1s_live) -- delivery needs no model call here.
  3. answered `done` -> mechanical acceptance: rs_lines now > baseline AND every commit:<sha> evidence is on a remote
     branch. Pass -> close + advance + start the next seat in the same tick. Fail -> reopen with the reason (wakes it).
     answered `cannot` -> close, mark skipped with the reason, advance.
  4. open -> nobody claimed it after CLAIM_WAIT_S -> skip (that seat has no chat to run it; the curator is told).
     claimed but rs_lines has not grown and the order has not changed for STALL_S -> reopen as a nudge; after MAX_NUDGES the step is skipped.

  python rlz_chain.py status            # the chain, one row per seat
  python rlz_chain.py tick [--dry-run]  # what the event watcher runs
  python rlz_chain.py seed <seat>:accepted ... | <seat>:<n>:<baseline_rs>   # adopt steps done by hand
Pool (operator 2026-11-27 「ai_theater 和 ai_nuwa 和 ai_metadata 和 ai_photo 這四個看電腦的算力在不影響前景的情況下跑完」):
  the seats in POOL run side by side and round after round: an accepted round starts that seat's next round in the
  same tick; a seat is finished when it answers `cannot` (nothing pure left to port) or goes silent. A new round is
  issued only while the box has headroom (load_grant.recent_power max <= POOL_ADMIT_W; unknown power = wait for the
  next tick), and every heavy job inside a round still asks load_grant. The sequential chain waits until the pool
  is finished, so at most the pool's seats do RLZ at once.
  python rlz_chain.py pool [<seat> ...]   # show, or replace, the pool ("-" = no pool)
Residue lane (operator 2026-11-29): after the port relay, cleanup rounds (worktrees, stray files, dead code) run
  side by side, lanes = power headroom, each seat only while it is quiet; accepted when the re-measured score drops.
  python rlz_chain.py residue [on|off]    # the lane, one row per seat; on/off = its own switch
State: _registry/rlz-chain.json (readers: tick, status, curator_line in the curator's prompt context).
Kill switch: "enabled": false in the state file.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HUB = Path(os.environ.get("AI_WORKSPACE") or Path(__file__).resolve().parents[2])
ENG = HUB / "_skill" / "engines"
STATE = HUB / "_registry" / "rlz-chain.json"
LOCK = STATE.with_suffix(".lock")
CURATOR_CWD = str(HUB / "ai_darkhero") if (HUB / "ai_darkhero").is_dir() else str(HUB)   # a follower: the hub root resolves to its own curator
CHAIN = ["ai_trader", "ai_metadata", "ai_ziyaoastro", "ai_nuwa", "ai_theater", "sdnext_a770", "ai_photo",
         "ai_career", "jci_taipei", "ai_network"]
TITLE = "RLZ: real Rust ports (rs_lines metric)"
TICK_EVERY_S = 900
CLAIM_WAIT_S = 3600
STALL_S = 2 * 3600
MAX_NUDGES = 3
LOCK_STALE_S = 900
NOWIN = 0x08000000
FINAL = ("accepted", "skipped", "finished")
# 2026-11-27 ai_theater#79: the fresh-order wake reached the seat's yin (review-only) chat, which answered `cannot`
# because its own operator brief forbids code edits; the step was then finished although nobody who may write code
# had seen it. A refusal about the CHAT's role (not about the work) re-issues the same round with that conversation
# listed in the order's `not_sessions`, which f1s_live does not wake for and curator_orders.claim refuses.
ROLE_REFUSAL = re.compile(r"禁止改程式|不(得|准|能|可)(改|寫)程式|無權寫|不接 ?RLZ|有權寫程式的對話|陰的任務|review[- ]only|"
                          r"not allowed to (write|change|edit) code|may not (write|edit) code", re.I)
POOL = ["ai_theater", "ai_nuwa", "ai_metadata", "ai_photo", "sdnext_a770"]
POOL_ADMIT_W = 450.0      # load_grant BUDGET_W 490 minus one 40 W step (210 / 250 until the 2026-12-11 lift)
# Level repulsion (spacing.py; operator 2026-11-27 EP11): pool starts were Poisson-clumped - 4 orders in the
# same second at 19:09:05 - so at most one new round starts per REPEL_S across the pool, wider than
# load_grant's 120 s observe window, so each start's load is seen before the next is admitted.
REPEL_S = 300
# Revival (operator 2026-11-27 「讓 ai_photo 自己推動完成 RLZ」): `finished` used to be terminal, so ai_photo's
# round 1 stayed dead after it pushed f113ca7 (rs_lines 2591 -> 2657) because the earlier `cannot` (no remote then)
# had already finished it, and its reopen request sat in the curator inbox. A finished pool seat now comes back
# on its own: (a) its HEAD moved, rs_lines is above the round's baseline and HEAD is on a remote -> that round is
# accepted and the next one starts; (b) it finished as unclaimed/silent -> the round is re-issued after REVIVE_S
# (the f1s_live fresh-order wake can now reach an idle chat). A real `cannot` with no new work stays finished.
REVIVE_S = 6 * 3600
# Second reader (operator 2026-12-01 「看能不能讓這種類型的建議下一步自動被陰陽架構推動而不是等我發」; on 2026-11-28 the
# operator typed 「繼續下一輪 RLZ」 into ai_nuwa after its own scan said NO_PORTABLE, and more ports were accepted): a
# seat's own "nothing left" does not end the loop by itself - it gets exactly one more round per rs_lines baseline,
# read by a subagent that did not write the scan; only if that round also gains nothing is the seat terminal.
SECOND_READER_S = 6 * 3600
MAX_DEFERS = 3   # a seat's "not yet" answer is re-issued this many times per step before it counts as final

sys.path.insert(0, str(Path(__file__).resolve().parent))   # own dir, not AI_WORKSPACE (tests point that at tmp)


def _orders():
    import curator_orders  # noqa: PLC0415 - heavy import only when a tick acts
    return curator_orders


def _machine() -> dict:
    """_registry/machine.json when it names THIS host (it is a tracked file: every checkout carries scar3's copy)."""
    try:
        import socket  # noqa: PLC0415
        doc = json.loads((HUB / "_registry" / "machine.json").read_text(encoding="utf-8-sig"))
        host = str(doc.get("hostname") or "").strip().lower()
        return doc if isinstance(doc, dict) and (not host or host == socket.gethostname().strip().lower()) else {}
    except (OSError, ValueError):
        return {}


def _curator_seat() -> str:
    """This machine's curator seat: curator_orders' answer, else machine.json, else the first curator folder that exists."""
    try:
        return str(_orders().curator())
    except Exception:  # noqa: BLE001 - a stand-in or a broken import falls back to the folders
        pass
    name = str(_machine().get("local_curator") or "").strip()
    return name or next((s for s in ("ai_darkhero", "ai_scar3") if (HUB / s).is_dir()), "")


def default_chain() -> list[str]:
    """Seat list when no chain is configured: this machine's own seats, never another machine's. darkhero (the fleet
    curator, has ai_darkhero) keeps the hardcoded list; any other host takes machine.json's maintain_seats, else the
    hardcoded list cut to folders that exist plus every ai_* git repo; its own curator seat is always in (self-run)."""
    own = [s for s in _machine().get("maintain_seats") or [] if isinstance(s, str)]
    base = own or list(CHAIN)
    out = [s for s in dict.fromkeys(base) if (HUB / s).is_dir()]
    if not (HUB / "ai_darkhero").is_dir():
        try:
            out += sorted(e.name for e in os.scandir(HUB) if e.name.startswith("ai_") and e.name not in out
                          and e.is_dir() and os.path.exists(os.path.join(e.path, ".git")))
        except OSError:
            pass
        cur = _curator_seat()
        if cur and cur not in out and (HUB / cur).is_dir():
            out.append(cur)
    return out


def load() -> dict:
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("steps"), dict):
            d.setdefault("chain", default_chain())
            return d
    except (OSError, ValueError):
        pass
    chain = default_chain()
    return {"schema": "rlz-chain/1", "enabled": True, "chain": chain, "steps": {},
            "pool": [s for s in POOL if s in chain or (HUB / s).is_dir()]}


def admit() -> tuple[bool, str]:
    """Headroom for one more RLZ lane: the plan's weekly pace first, then recent CPU+A770 package power from
    load_grant's sensor read."""
    try:
        import f1s_model_lane  # noqa: PLC0415
        ahead, why = f1s_model_lane.pace()
    except Exception:  # noqa: BLE001 - an unreadable pace never stops the relay
        ahead, why = False, ""
    if ahead:
        return False, why + ": no new RLZ round until the pace is back under linear"
    try:
        import load_grant_client  # noqa: PLC0415
        pw = load_grant_client.recent_power()
    except Exception as exc:  # noqa: BLE001 - no sensor = no new lane this tick
        return False, f"power unknown ({exc})"
    if not pw.get("ok"):
        if pw.get("reason") == "no_sensor_log" and not os.path.isdir(load_grant_client.RING):
            return _admit_cpu()                # a follower without the hwlog ring (scar3): no power sensor to read
        return False, f"power unknown ({pw.get('reason')})"
    if pw["max_w"] > POOL_ADMIT_W:
        return False, f"box at {pw['max_w']} W > {POOL_ADMIT_W:.0f} W"
    return True, f"box at {pw['max_w']} W"


CPU_ADMIT_PCT = 50.0              # hosts with no power sensor: one lane while the CPU is under this


def _admit_cpu() -> tuple[bool, str]:
    """One lane, sized by CPU load, on a host that has no sensor ring at all. A ring that exists but is stale or
    unreadable stays `power unknown` (darkhero: no reading = no new load)."""
    try:
        import psutil  # noqa: PLC0415
        pct = psutil.cpu_percent(interval=1.0)
    except Exception as exc:  # noqa: BLE001
        return False, f"power unknown (no sensor ring, cpu unreadable: {exc})"
    if pct > CPU_ADMIT_PCT:
        return False, f"no power sensor here; cpu at {pct:.0f}% > {CPU_ADMIT_PCT:.0f}%"
    return True, f"no power sensor here; cpu at {pct:.0f}%"


def save(d: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATE)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _epoch(s: str | None) -> float:
    try:
        return time.mktime(time.strptime(s or "", "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return 0.0


def _run(cmd: list[str], cwd: str | None = None, timeout: int = 300) -> str:
    p = subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=cwd, creationflags=NOWIN if os.name == "nt" else 0)
    return (p.stdout or b"").decode("utf-8", "replace")


def rs_lines(seat: str) -> int | None:
    out = _run([sys.executable, str(ENG / "f1s_nonrust_count.py"), "--share", str(HUB / seat)])
    m = re.search(r"rs_lines (\d+)", out)
    return int(m.group(1)) if m else None


def on_remote(seat: str, sha: str) -> bool:
    out = _run(["git", "-C", str(HUB / seat), "branch", "-r", "--contains", sha], timeout=60)
    return any(line.strip() for line in out.splitlines())


# --- Lean gate (operator 2026-11-28, video 4rdbey8wSGk: Andrew Sutherland's check of the 17M-line RH proof) ----------
# A Lean file that compiles proves only that it passed THAT checker. So an RLZ round that touched Lean is accepted only
# when, read from git objects at the claimed commit (never the seat's working tree, which a hook or a stray file could
# change): L1 every proof file has a pinned challenge (X.lean <-> XChallenge.lean, Solution.lean <-> Challenge.lean);
# L2 the challenge was registered before the proof: unchanged this round, or its last change in an earlier commit than
# the proof's first change; L3 _lean/comparator.py says MATCH (same kernel types, standard axioms only, leanchecker
# replay, nanoda second kernel in Rust); L4 the grader itself passed its canaries (comparator selftest) in the last
# 24 h; L5 a SHA-256 certificate of what was checked goes into the close note so anyone can re-run and compare.
LEAN_DIR = HUB / "_lean"
SELFTEST_TTL_S = 24 * 3600


def _git(seat: str, *args: str, timeout: int = 60) -> str:
    return _run(["git", "-C", str(HUB / seat), *args], timeout=timeout)


def challenge_for(path: str) -> str | None:
    """Pinned-statement partner of a proof file, or None when `path` is itself a challenge / not Lean."""
    if not path.endswith(".lean"):
        return None
    head, _, name = path.rpartition("/")
    stem = name[:-5]
    if stem.endswith("Challenge") or stem.lower().endswith("challenge"):
        return None
    chal = "Challenge.lean" if stem == "Solution" else stem + "Challenge.lean"
    return f"{head}/{chal}" if head else chal


def _commits_touching(seat: str, rng: str, path: str) -> list[str]:
    """Commits in `rng` that touched `path`, oldest first."""
    out = _git(seat, "log", "--reverse", "--format=%H", rng, "--", path)
    return [x.strip() for x in out.splitlines() if x.strip()]


def _gitb(seat: str, *args: str) -> bytes:
    p = subprocess.run(["git", "-C", str(HUB / seat), *args], capture_output=True, timeout=60,
                       creationflags=NOWIN if os.name == "nt" else 0)
    return p.stdout or b""


def point5(seat: str, shas: list[str]) -> list[str]:
    """Order point 5, read from git objects at the last claimed commit. [] = met; else reasons naming the missing part.
    (a) a tracked rust/bin/<x>.exe whose sha256 equals its SHA256SUMS line and which a claimed commit added/changed;
    (b) a production .py (not test_*/*_test/conftest) that carries the rlz_bin shim ("SHA256SUMS") and names that exe."""
    if not shas:
        return ["point5: no rust/bin exe"]
    import hashlib
    last = shas[-1]
    # A seat folder nested in a bigger repo (the hub): ls-tree/grep/diff-tree print cwd-relative paths, so `show` needs the
    # "./" form (else it reads from the repo root) and diff-tree needs --relative. Both are no-ops for a seat that owns its repo.
    names = [n for n in _gitb(seat, "ls-tree", "-r", "--name-only", last, "--", "rust/bin").decode("utf-8", "replace").splitlines()
             if n.lower().endswith(".exe")]
    sums = _gitb(seat, "show", f"{last}:./rust/bin/SHA256SUMS").decode("utf-8", "replace")
    want = {p[1]: p[0].lower() for p in (ln.split() for ln in sums.splitlines()) if len(p) >= 2}
    touched = set()
    for s in shas:
        touched |= set(_gitb(seat, "diff-tree", "--relative", "--no-commit-id", "--name-only", "-r", s, "--", "rust/bin")
                       .decode("utf-8", "replace").splitlines())
    good = [n for n in names if n in touched and want.get(n.rsplit("/", 1)[-1])
            == hashlib.sha256(_gitb(seat, "show", f"{last}:./{n}")).hexdigest()]
    if not good:
        return ["point5: no rust/bin exe (tracked, in SHA256SUMS with matching hash, changed by this round)"]
    stems = [re.escape(n.rsplit("/", 1)[-1][:-4]) for n in good]
    rx = re.compile(r"""["']?(?:%s)(?:\.exe)?["']""" % "|".join(stems))
    for hit in _gitb(seat, "grep", "-l", "-F", "SHA256SUMS", last, "--", "*.py").decode("utf-8", "replace").splitlines():
        path = hit.split(":", 1)[1] if ":" in hit else hit
        base = path.rsplit("/", 1)[-1]
        if base.startswith("test_") or base.endswith("_test.py") or base == "conftest.py" or path.startswith("rust/bin/"):
            continue
        if rx.search(_gitb(seat, "show", f"{last}:./{path}").decode("utf-8", "replace")):
            return []
    return ["point5: no shim caller (no production .py carrying the rlz_bin shim and naming the exe)"]


def _selftest_green(d: dict, now: float) -> str | None:
    """None when the grader passed its canaries within SELFTEST_TTL_S; else why not (runs it when stale)."""
    st = d.get("lean_selftest") or {}
    age = now - float(st.get("at_ts") or 0)
    if st.get("ok") and age < SELFTEST_TTL_S:
        return None
    if st and not st.get("ok") and age < 3600:   # a red grader is retried hourly, not every tick
        return f"comparator selftest not green ({st.get('passed')}/{st.get('total')}), retry after 1 h"
    try:
        out = _run([sys.executable, str(LEAN_DIR / "comparator.py"), "selftest"], timeout=3600)
        res = json.loads(out[out.index("{"):])
        ok = res.get("total", 0) > 0 and res.get("passed") == res.get("total")
    except (ValueError, json.JSONDecodeError, subprocess.TimeoutExpired):
        res, ok = {}, False
    d["lean_selftest"] = {"ok": ok, "at_ts": now, "at": _now(), "passed": res.get("passed"), "total": res.get("total")}
    return None if ok else f"comparator selftest not green ({res.get('passed')}/{res.get('total')})"


def _compare(chal_src: str, sol_src: str) -> dict:
    sys.path.insert(0, str(LEAN_DIR))
    try:
        import comparator  # noqa: PLC0415
        return comparator.compare(chal_src, sol_src)
    finally:
        sys.path.remove(str(LEAN_DIR))


def _grant() -> str | None:
    """None when load_grant lets a Lean compile run now; else why not (no sensor = no load added blind)."""
    try:
        import load_grant_client  # noqa: PLC0415
        g = load_grant_client.try_grant("rlz_chain/lean", 40.0)
        return None if g.get("ok") else f"load_grant: {g.get('reason') or 'held'}"
    except Exception:  # noqa: BLE001
        return "load_grant unavailable"


def lean_gate(d: dict, seat: str, step: dict, shas: list[str], now: float) -> dict:
    """{'state': 'pass'|'reject'|'wait', 'why': [...], 'cert': sha256|None, 'files': n} for the Lean this round changed."""
    import hashlib  # noqa: PLC0415
    if not shas:
        return {"state": "pass", "why": [], "cert": None, "files": 0}
    # topological, not by commit time: commits made in the same second sort arbitrarily by date
    walk = _git(seat, "rev-list", "--topo-order", *shas, *([f"^{step['base_sha']}"] if step.get("base_sha") else []),
                timeout=120).split()
    claimed = set(shas)
    ordered = [x for x in walk if any(x.startswith(c) or c.startswith(x) for c in claimed)]
    tip = ordered[0] if ordered else shas[-1]
    base = step.get("base_sha") or ((ordered[-1] if ordered else shas[0]) + "^")
    rng = f"{base}..{tip}"
    changed = [f for f in _git(seat, "diff", "--name-only", "--diff-filter=AMR", base, tip).splitlines()
               if f.endswith(".lean")]
    proofs = [f for f in changed if challenge_for(f)]
    if not proofs:
        return {"state": "pass", "why": [], "cert": None, "files": 0}
    why, rows = [], []
    for f in proofs:
        chal = challenge_for(f)
        chal_src = _git(seat, "show", f"{tip}:{chal}")
        if not chal_src.strip():
            why.append(f"L1 {f}: no pinned challenge {chal} (題目要先登記)")
            continue
        c_commits, p_commits = _commits_touching(seat, rng, chal), _commits_touching(seat, rng, f)
        if c_commits and p_commits:
            order = [x for x in reversed(_git(seat, "rev-list", rng).split())]
            if order.index(c_commits[-1]) >= order.index(p_commits[0]):
                why.append(f"L2 {f}: challenge changed in the same or a later commit than the proof "
                           f"({c_commits[-1][:10]} vs {p_commits[0][:10]})")
                continue
        if why:
            continue
        rows.append((f, chal, chal_src, _git(seat, "show", f"{tip}:{f}")))
    if why:
        return {"state": "reject", "why": why, "cert": None, "files": len(proofs)}
    held = _grant()
    if held:
        return {"state": "wait", "why": [held], "cert": None, "files": len(proofs)}
    bad = _selftest_green(d, now)
    if bad:
        return {"state": "wait", "why": [f"L4 {bad}"], "cert": None, "files": len(proofs)}
    lines = [f"{seat} {tip}"]
    for f, chal, chal_src, sol_src in rows:
        res = _compare(chal_src, sol_src)
        verdict = res.get("verdict")
        lines.append(f"{f} {res.get('challenge_sha256')} {res.get('solution_sha256')} {verdict}")
        if verdict != "MATCH":
            why.append(f"L3 {f}: comparator {verdict}: {'; '.join(map(str, res.get('reasons') or []))[:240]}")
    if why:
        state = "wait" if all(" UNKNOWN" in w for w in why) else "reject"
        return {"state": state, "why": why, "cert": None, "files": len(proofs)}
    cert = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
    return {"state": "pass", "why": [], "cert": cert, "files": len(proofs), "lines": lines}


# --- F1S state rides every RLZ order (operator 2026-11-28 「RLZ是f1s的一部分 一定要一起跑」) ---------------------
# The free-pool table and the token-waste meter already exist (pool_tiers.py, f1s_waste.py); both read cached files in
# under a second at no model cost, so each order carries the seat's own numbers at issue and each acceptance records
# them again, instead of a seat porting code blind to where its tokens go.
def f1s_state(seat: str) -> dict:
    """{'waste': [lines], 'top': cause|None, 'weightM': float|None, 'pool': str} for one seat; UNKNOWN when unreadable."""
    try:
        out = _run([str(ENG / "rust" / "target" / "deploy" / "hub.exe"), "usage", "status", "--seat", seat], timeout=60)  # GB-5: f1s_waste status -> hub.exe
    except (OSError, subprocess.TimeoutExpired):  # a missing hub.exe is an unknown meter, not a failed issue
        out = ""
    lines = [x for x in out.splitlines() if x.strip() and not x.startswith("F1S LEVERAGE")]
    top = weight = None
    row = next((x for x in lines if x.split()[:1] == [seat]), None)
    if row:
        parts = row.split()
        top = parts[-1]
        try:
            weight = float(parts[1])
        except (IndexError, ValueError):
            weight = None
    try:
        doc = json.loads(_run([sys.executable, str(ENG / "pool_tiers.py"), "status"], timeout=60))
        ok = sum((v or {}).get("ok", 0) for v in (doc.get("tiers_24h") or {}).values())
        pool = (f"free pool {'on' if doc.get('enabled') else 'OFF'}, pressure {'yes' if doc.get('pressure') else 'no'}, "
                f"{ok} ok calls fleet-wide in 24 h, {seat} used {(doc.get('seats_24h') or {}).get(seat, 0)}")
    except (ValueError, subprocess.TimeoutExpired):
        pool = "free pool UNKNOWN (pool_tiers.py status unreadable)"
    return {"waste": lines[:3] or ["token meter UNKNOWN (hub.exe usage status gave nothing)"], "top": top,
            "weightM": weight, "pool": pool}


def _f1s_block(seat: str, st: dict) -> str:
    waste = "\n".join("    " + x for x in st["waste"])
    return f"""F1S 同步（RLZ 是 F1S 的一部分，operator 2026-11-28）——發令時量到的你這個 cwd：
  token 用量（f1s_waste.py，7 天，Opus 加權百萬）：
{waste}
  {st['pool']}
  規則：①能由驗證器把關的文字工作（掃 inventory、解釋 golden diff、草擬測試資料、讀長檔摘要）一律走免費池（技能 mtm-api-pool-offload，`_llm.Pool`），不用 Claude token；②Agent 子代理用 Sonnet，不准 Opus 子代理跑機械活；③不輪詢（tail/cat 迴圈改 Monitor 或摘要腳本）；④最大浪費原因是 {st['top'] or 'UNKNOWN'}，這一輪若碰到就順手修並在 note 寫一句；⑤answer 前跑 `C:/ai_workspace/_skill/engines/rust/target/deploy/hub.exe usage status --seat {seat}`，把那一列貼進 --note。驗收時 rlz_chain 會再量一次，記在這一棒的紀錄裡。
"""


# deployed fleet-skill copies (fleet-skill-sync writes them into every seat): not the seat's junk, never counted
SKILL_SURFACE = re.compile(r"(^|[ /\"])\.(claude|cursor|agents)/(skills|agents)(/|\"|$)")


# retire-in-place stock (operator 2026-11-29 「為什麼有那麼多留不會再去運作的垃圾檔案習慣」): folders and copies a session
# or engine parked beside the data instead of moving to _delete/. Counted so a cleanup round has to drain them.
RETIRE_DIRS = {"_old", "_bak", "_backup", "_backups", "_archive", "_archived", "_deprecated", "_unused", "old_versions", "_frames"}
RETIRE_FILE = re.compile(r"\.(bak|orig|old)$|\.bak[-.]|\.MIGRATED-bak$|_old\.[a-z0-9]{1,5}$", re.I)
RETIRE_SKIP = {".git", ".venv", "venv", "node_modules", "_delete", "__pycache__", "target", "env", "secrets", "_secrets", ".pfx",
               "site-packages", "dist", ".next", "_worktrees", "worktrees"}
RETIRE_ROOTS = {"ai_photo": (r"C:\scss\_photo_index",)}       # data a seat owns outside its folder (f1s_control.OFF_TREE adds its own)
RETIRE_DEPTH = 7
RETIRE_CAP = 60_000               # directory entries looked at per root: a huge data tree stops the walk, the count stays a floor


def retired(roots) -> tuple[int, list[str]]:
    """(count, first paths) of retire-in-place folders and backup copies under the roots. A parked folder counts once and is
    not walked into."""
    n, shown, budget = 0, [], RETIRE_CAP
    for root in roots:
        stack = [(str(root), 0)]
        while stack and budget > 0:
            here, depth = stack.pop()
            try:
                entries = list(os.scandir(here))
            except OSError:
                continue
            budget -= len(entries)
            if any(e.name in ("Local State", "Preferences") for e in entries):
                continue                                # a browser profile: LOG.old / Bookmarks.bak are the browser's own files
            for e in entries:
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                low = e.name.lower()
                if is_dir:
                    if low in RETIRE_DIRS:
                        n += 1
                        shown.append(e.path) if len(shown) < 12 else None
                    elif low not in RETIRE_SKIP and depth < RETIRE_DEPTH and not SKILL_SURFACE.search("/" + e.path.replace("\\", "/") + "/"):
                        stack.append((e.path, depth + 1))
                elif RETIRE_FILE.search(e.name):
                    n += 1
                    shown.append(e.path) if len(shown) < 12 else None
    return n, shown


def retire_roots(seat: str) -> list[str]:
    extra = list(RETIRE_ROOTS.get(seat, ()))
    try:
        import f1s_control
        extra += list(f1s_control.OFF_TREE.get(seat, ()))
    except Exception:  # noqa: BLE001 - the seat's own folder is still counted
        pass
    return [str(HUB / seat)] + [x for x in dict.fromkeys(extra) if os.path.isdir(x)]


REUSE_LEDGER = HUB / "_registry" / "f1s-reuse.json"
BORN_TOP = 8
_born_cache: dict = {}


def born_families(seat: str) -> tuple[int | None, list[dict], float]:
    """(count, top rows by file count, ledger time) of the per-run file families f1s_reuse last found under `seat`. Reads
    the ledger f1s_reuse.py tick already wrote (its `born` list): an order issue never walks the disk for it. None = no ledger."""
    try:
        mt = REUSE_LEDGER.stat().st_mtime
        if _born_cache.get("key") != (str(REUSE_LEDGER), mt):
            doc = json.loads(REUSE_LEDGER.read_text(encoding="utf-8"))
            _born_cache.update(key=(str(REUSE_LEDGER), mt), rows=[r for r in doc.get("born") or [] if isinstance(r, dict)])
    except (OSError, ValueError, AttributeError):
        return None, [], 0.0
    rows = sorted((r for r in _born_cache["rows"] if r.get("cwd") == seat), key=lambda r: -int(r.get("n") or 0))
    return len(rows), rows[:BORN_TOP], mt


def residue(seat: str) -> dict:
    """What RLZ sweeps on the way (operator 2026-11-29 「如何處理無用worktree 廢檔案 無用程式碼的問題 嚴格講RLZ的過程
    就可以順便處理掉」): extra git worktrees (and how many hold nothing unique), untracked files, and the dead /
    duplicate functions f1s_prune last counted. Detection is reused (fleet-hygiene.py, f1s_prune.py's ledger); a
    number that cannot be read is None and prints UNKNOWN."""
    out = {"worktrees": None, "worktrees_safe": None, "worktrees_orphan": None, "untracked": None, "dead": None,
           "duplicates": None, "retired": None, "retired_paths": None, "born": None, "born_rows": None, "target_mb": None}
    out["born"], rows, _ = born_families(seat)
    out["born_rows"] = rows or None
    out["target_mb"] = target_mb(seat)
    root = HUB / seat
    if root.is_dir():
        out["retired"], out["retired_paths"] = retired(retire_roots(seat))
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("fleet_hygiene_rlz", ENG / "fleet-hygiene.py")
        fh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fh)
        blocks = fh._worktree_blocks(root)
        top = blocks[0].splitlines()[0][len("worktree "):] if blocks else ""
        if blocks and os.path.normcase(os.path.normpath(top)) != os.path.normcase(os.path.normpath(str(root))):
            out["worktrees"] = out["worktrees_safe"] = out["worktrees_orphan"] = 0   # tracked inside the hub repo: its copies are the hub's
        elif blocks:
            out["worktrees"] = max(len(blocks) - 1, 0)
            out["worktrees_safe"] = len(fh.stale_agent_worktrees(root, blocks, time.time()))
            out["worktrees_orphan"] = len(fh._orphan_worktree_dirs(root, blocks))
    except Exception:  # noqa: BLE001 - a missing or broken hygiene engine leaves the counts UNKNOWN
        pass
    try:
        st = subprocess.run(["git", "status", "--porcelain", "--ignore-submodules=all", "--", "."], cwd=str(root), capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=120, creationflags=NOWIN)
        if st.returncode == 0:
            out["untracked"] = sum(1 for x in st.stdout.splitlines() if x.startswith("??") and not SKILL_SURFACE.search(x))
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        cwds = json.loads((HUB / "_registry" / "f1s-prune.json").read_text(encoding="utf-8")).get("cwds") or {}
        code = next((v.get("code") or {} for k, v in cwds.items() if os.path.basename(k) == seat), None)
        if code is not None:
            out["dead"], out["duplicates"] = code.get("dead"), code.get("duplicates")
    except (OSError, ValueError, AttributeError):
        pass
    return out


def target_mb(seat: str) -> int | None:
    """MB of cargo build output kept inside the seat's rust/ folder (a `target` directory that holds release/ or debug/)."""
    base = HUB / seat / "rust"
    if not base.is_dir():
        return None
    total = 0
    for dp, dns, _ in os.walk(base):
        for d in list(dns):
            if d == "target" and any((Path(dp) / d / x).is_dir() for x in ("release", "debug")):
                dns.remove(d)
                for dp2, _, fns in os.walk(Path(dp) / d):
                    for fn in fns:
                        try:
                            total += os.path.getsize(os.path.join(dp2, fn))
                        except OSError:
                            pass
    return total // (1024 * 1024)


def _born_text(seat: str, r: dict) -> str:
    rows = r.get("born_rows") or []
    if not rows:
        return ""
    lines = chr(10).join(f"    -{x.get('family')}：{x.get('n')} 個檔、{int(x.get('bytes') or 0) // 1000} KB、最後一個 {x.get('last_h', '?')} h 前、寫入端 "
                      f"{x.get('writer') or '無程式（對話手動產生）'}（{x.get('verdict')}）" for x in rows)
    return f"""
  產生廢檔的寫入端（f1s_reuse.py 帳本，{seat} 共 {r.get('born')} 個每次執行都生新檔、沒人讀的檔案家族，列前 {len(rows)}；完整：`python C:/ai_workspace/_skill/engines/f1s_reuse.py born --cwd C:/ai_workspace/{seat}`）：
{lines}
  規則⑤：先修寫入端，再清舊檔。寫入端改成三選一：覆寫同一個固定檔名（資料附加在檔內）、改寫到 %TEMP%、或由寫入端自己給過期時間並汰除自己的檔；修完才把既有的檔搬到 `C:/ai_workspace/_delete/<日期>-{seat}/`（只搬不修，下一輪數字會回來）。真的是資料的家族（例如腳本會讀的研究原始資料快取）不搬，在 --note 寫出讀它的程式（檔案:函式）。"""


def _residue_block(seat: str, r: dict) -> str:
    n = lambda k: "UNKNOWN" if r.get(k) is None else r[k]   # noqa: E731
    return f"""順便清理（operator 2026-11-29「RLZ的過程就可以順便處理掉」）——發令時量到的 {seat}：
  多出來的 worktree {n('worktrees')} 個（其中 {n('worktrees_safe')} 個已併入主線、沒有未提交修改、超過 7 天；另有 {n('worktrees_orphan')} 個 git 已不認的殘留資料夾）；未追蹤檔案 {n('untracked')} 個；無人呼叫的函式 {n('dead')} 個、重複函式 {n('duplicates')} 組（f1s_prune.py 上次掃描）；就地退役的資料夾與備份副本 {n('retired')} 個（_old／_bak／_archive／_frames 資料夾、.bak／.orig／.MIGRATED-bak／*_old.* 檔，含 {seat} 在資料夾外的資料目錄）{"：" + "、".join(r.get("retired_paths") or []) + (" …" if (r.get("retired") or 0) > len(r.get("retired_paths") or []) else "") if r.get("retired") else ""}。
  規則：①每移植完一條路徑、等價測試綠燈之後，同一個 commit 就刪掉被取代的那段 Python 和只服務它的測試／輔助碼，不留兩份；②已併入主線又沒有未提交修改的 worktree：整個資料夾搬到 `C:/ai_workspace/_delete/<日期>-worktrees/`，再 `git worktree prune`；有未提交修改或未併入的 commit 的 worktree 不動，把路徑列在 --note；③這一輪自己產生的中間檔（log、暫存輸出、build 產物）同一步搬到 `_delete/`，該忽略的寫進 .gitignore，不 commit；④一律搬到 `_delete/`，不永久刪除。清單：`python C:/ai_workspace/_skill/engines/fleet-hygiene.py fleet`（worktree）、`python C:/ai_workspace/_skill/engines/f1s_prune.py scan --cwd C:/ai_workspace/{seat}`（死碼）。驗收時 rlz_chain 會再量一次這幾個數字，記在這一棒的紀錄裡。{_born_text(seat, r)}
"""


def second_reader_block(base, reason) -> str:
    return f"""
SECOND READER ROUND (operator 2026-12-01：「看能不能讓這種類型的建議下一步自動被陰陽架構推動而不是等我發」；2026-11-28 在 ai_nuwa 親手打「繼續下一輪 RLZ」後又完成了多輪移植)。
The previous round ended with this seat's own "nothing left" at rs_lines {base}: {reason}
A writer's own scan does not end the loop. Do this round as follows:
1. Start an Agent subagent that did not write that scan. It lists candidates under the wider reading: a Python path counts when its computation can be split from its I/O (Rust takes the computed part, Python keeps the thin I/O shell); output per candidate file:function, line count, and why portable or not.
2. Port the best candidate with byte-identical parity, as in every RLZ round.
3. If the second reader also finds none, answer --cannot and paste its per-file table. That answer ends the loop for this seat until its code changes; this round is not issued twice at the same rs_lines.
"""


def prompt(seat: str, nxt: str, base: int | None, done_note: str, rnd: int = 0, pool: list | None = None,
           second: dict | None = None) -> str:
    text = _prompt(seat, nxt, base, done_note, rnd, pool)
    if second:
        text += second_reader_block(second.get("base"), second.get("reason", ""))
    return text


def _prompt(seat: str, nxt: str, base: int | None, done_note: str, rnd: int = 0, pool: list | None = None) -> str:
    if pool:
        flow = ("Operator 2026-11-27：「ai_theater 和 ai_nuwa 和 ai_metadata 和 ai_photo 這四個看電腦的算力在不影響前景的情況下跑完」。"
                f"{'、'.join(pool)} 平行跑，這是你的第 {rnd} 輪；電腦有餘裕才發下一輪，重工作一律經 load_grant 排隊。")
        after_ok = "通過就自動發你的下一輪，一直到你 answer --cannot 說沒有可移植的純計算路徑為止（那就是跑完）"
    else:
        flow = f"一次只有一個 cwd 做 RLZ，依序：{' → '.join(CHAIN)}。"
        after_ok = f"通過就交棒給 {nxt}"
    gate = f"C:/ai_workspace/ai_darkhero/rust/target/deploy/tray.exe load-grant run --owner {seat}/rlz --step 40 -- <cmd>"
    return f"""【F1S 校正令 {seat} RLZ — 你是 RLZ 接力的這一棒，由你這個主對話主導】

Operator 2026-11-27 原話：「RLZ的過程應當你監督各cwd的主對話去執行而不是都在你這邊執行…合理安排RLZ的進度」、「前景與claude對話不准回應慢」。
{flow}{done_note}
這張令由 rlz_chain.py 自動發出；你 answer 之後它會自動驗收（rs_lines 有增加，而且 commit 已在 remote），{after_ok}。
Lean 驗收（2026-11-28 起，影片 4rdbey8wSGk）：這一輪改到的每個 Lean 證明檔 X.lean 都要有題目檔 XChallenge.lean（只有定義與 `sorry` 結尾的定理），題目要在證明之前的 commit 先登記、之後不准改；驗收從 git 物件讀檔（不看工作目錄），用 `python C:/ai_workspace/_lean/comparator.py compare --challenge XChallenge.lean --solution X.lean` 判 MATCH（kernel 型別一致、只准標準 axiom、leanchecker 重放、nanoda 第二核心），通過才會發 SHA-256 證明憑證。提交前自己先跑一次。

目標：拉高真正的 Rust 移植量。指標 rs_lines，量法：`python C:/ai_workspace/_skill/engines/f1s_nonrust_count.py --share C:/ai_workspace/{seat}`，發令時 rs_lines={base if base is not None else 'UNKNOWN'}。

1. 挑列：從 {seat} 自己的純計算 Python 模組挑（有 rust/inventory.tsv 就從那裡挑，沒有就用 f1s_nonrust_count 的輸出找最大的純計算檔）。每一列都要有等價測試，證明 Python 與 Rust 的輸出 byte-identical；測試要在同一次執行裡，對同一批輸入並排跑 Python 原版與 Rust 二進位檔再比對，不能只比對事先存好的預期輸出。
2. 負載規則（硬規則）：每次 cargo build/test 或大型 pytest 都要包一層 `{gate}`；cargo 一律加 `-j 4`；同一時間只跑一個重工作；前景必須順暢；A770 負載先經 load_grant。
3. 每一輪：測試綠燈 → 用 git_smart 提交並推送 → 記下 rs_lines 前後數字。
4. 做完或卡住時回覆：`python C:/ai_workspace/_skill/engines/curator_orders.py answer {seat} <n> --evidence commit:<sha> [commit:<sha> ...] --note "rs_lines <前> -> <後>; tests <n> passed; 移除的限制 <牆鐘時間|常駐記憶體|常駐 Python 行程|依賴|追隨機跑不了> <前> -> <後>; target MB <前> -> <後>; 剩下什麼與原因"`。移除的限制只能選一種，數字是同一個指令、同一批輸入量到的一組前後值（例如牆鐘秒數）。不能做就用 `--cannot "<原因>"`，這一棒會跳過，不會卡住整條接力。
   2 小時內 rs_lines 沒有增加也沒有回覆，會收到催促；催 {MAX_NUDGES} 次後這一棒會被跳過。
5. 移植算數的條件：二進位檔要用 `python C:/ai_workspace/_skill/engines/rlz_bin.py build {seat} <crate>` 建出並追蹤在 rust/bin（含 SHA256SUMS），正式路徑要有呼叫者經 `rlz_bin.py shim` 印出的驗證 shim 執行它、失敗時退回 Python；answer 的 --note 要寫呼叫者 file:line。新 clone 與沒有 cargo 的機器（altos）必須能直接跑。
6. 專案資料夾裡的 rust/**/target 是建置產物，不是成果：建置一律用 `rlz_bin.py build`（輸出進共用建置目錄，不進專案資料夾）；crate 自己的測試用 `python C:/ai_workspace/_skill/engines/rlz_bin.py cargo {seat} <crate> -- test`；寫死 `target/release` 的測試或呼叫者，改指向 rust/bin 裡追蹤的 exe（經 shim）；最後對該 crate 執行 `cargo clean`。answer 的 --note 寫 target MB 前 -> 後（量法：`python C:/ai_workspace/_skill/engines/rlz_bin.py status {seat}`）。

全部在你這個主對話做：要平行或要另一方驗證就開本對話的 Agent 子代理（進度顯示在本對話，不開側欄），不另開陰／陽對話；只有需要自己脈絡的獨立大項才開一個 Opus 子對話，完成即封存（operator 2026-12-12，f1s_tiers.py）。

{_f1s_block(seat, f1s_state(seat))}
{_residue_block(seat, residue(seat))}
開始前先 `curator_orders.py claim {seat} <n>`。

Anthropic 把 API 從 Python 改寫成 Rust 的四條教訓（operator 指定要套用）：
1. 只改最慢的一小塊只省一成 CPU，整條路徑一起改才省七成：挑一整條可以獨立運作的路徑，不要只挑零碎函式。
2. 單元測試過了 98%，拿真實流量卻只有 1/4 對得上（例如 emoji 轉義）：用真實輸入回放，做 byte-level 比對，ensure_ascii、浮點數 repr、key 順序都要一致。
3. 有 agent 把預期輸出直接抄進去湊數：golden 檔用 sha256 鎖住，寫程式的人碰不到，由另一方（Agent 子代理）驗證。
4. 先走影子流量、逐步切換；移植期間凍結那一段 Python 的功能變更。
"""


def _find(seat: str, n: int) -> dict | None:
    for o in _orders().load(seat)["orders"]:
        if o.get("n") == n:
            return o
    return None


def _start(d: dict, seat: str, log: list, dry: bool, pool: list | None = None) -> None:
    chain = d["chain"]
    note, nxt, rnd = "", "", 0
    if pool:
        old = d["steps"].get(seat) or {}
        rnd = int(old.get("round") or (1 if old.get("status") == "accepted" else 0)) + 1
        if old.get("status") == "retry":          # same round again, not the next one
            rnd = max(1, rnd - 1)
        if old.get("status") == "accepted":
            note = f"你上一輪已驗收：rs_lines {old.get('baseline')} → {old.get('after')}。"
            if not dry:
                d.setdefault("rounds", {}).setdefault(seat, []).append(
                    {k: old.get(k) for k in ("round", "n", "baseline", "after", "at")})
    else:
        nxt = next((s for s in chain[chain.index(seat) + 1:]), "（接力結束）")
        prev = [s for s in chain[:chain.index(seat)] if d["steps"].get(s, {}).get("status") == "accepted"]
        if prev:
            p = d["steps"][prev[-1]]
            note = f"上一棒 {prev[-1]} 已驗收：rs_lines {p.get('baseline')} → {p.get('after')}。"
    base = rs_lines(seat)
    if dry:
        log.append(f"would start {seat} (rs_lines {base})")
        return
    if seat == _curator_seat():     # an order corrects another cwd, not the curator: its round is its own, measured the same
        d["steps"][seat] = {"status": "skipped", "reason": "curator seat: self-run, no order issued", "self": True,
                            "baseline": base, "at": _now()}
        log.append(f"{seat} is this machine's curator: self-run (rs_lines {base}), no order")
        return
    co = _orders()
    sr = (d.get("second_reader") or {}).get(seat)
    prev = d["steps"].get(seat) or {}
    second = sr if sr and sr.get("base") in (base, prev.get("baseline")) and prev.get("status") == "retry" else None
    banned = list((d["steps"].get(seat) or {}).get("not_sessions") or [])
    for o in co.open_orders(seat):
        if str(o.get("title", "")).startswith("RLZ"):
            co.close(seat, o["n"], cwd=CURATOR_CWD, note="superseded by rlz_chain")
            log.append(f"{seat}#{o['n']} superseded")
    try:
        o = co.issue(seat, TITLE, prompt(seat, nxt, base, note, rnd, pool, second), cwd=CURATOR_CWD,
                     not_sessions=banned, station=True)
    except Exception as exc:  # noqa: BLE001 - an unknown seat must not stop the relay
        d["steps"][seat] = {"status": "skipped", "reason": f"issue failed: {exc}", "at": _now()}
        log.append(f"{seat} skipped: {exc}")
        return
    d["steps"][seat] = {"status": "open", "n": o["n"], "baseline": base, "issued_at": o["issued_at"], "nudges": 0}
    head_sha = _head(seat)
    if re.fullmatch(r"[0-9a-f]{40}", head_sha):
        d["steps"][seat]["base_sha"] = head_sha
    fs = f1s_state(seat)
    d["steps"][seat]["f1s_at_issue"] = {"weightM": fs["weightM"], "top": fs["top"], "pool": fs["pool"]}
    d["steps"][seat]["residue_at_issue"] = residue(seat)
    if prev.get("defers") and prev.get("baseline") == base:   # the "not yet" count belongs to the baseline
        d["steps"][seat]["defers"] = prev["defers"]
    if banned:
        d["steps"][seat]["not_sessions"] = banned
    if pool:
        d["steps"][seat]["round"] = rnd
    log.append(f"{seat}#{o['n']} issued (rs_lines {base})" + (f" round {rnd}" if pool else ""))


def _judge(d: dict, seat: str, step: dict, o: dict, log: list, dry: bool, now: float) -> bool:
    """True when the step reached a final state (accepted/skipped) this tick."""
    co = _orders()
    ans = o.get("answer") or {}
    if o.get("status") == "cannot" and ROLE_REFUSAL.search(str(ans.get("reason") or "")) and ans.get("session"):
        if not dry:
            co.close(seat, step["n"], cwd=CURATOR_CWD, note="rlz_chain: role refusal -> retry without that chat")
            step["not_sessions"] = sorted(set(step.get("not_sessions") or []) | {str(ans["session"])})
            step.update(status="retry", reason=f"role refusal by {str(ans['session'])[:8]}", at=_now())
        log.append(f"{seat}#{step['n']} role refusal by {str(ans.get('session'))[:8]} -> retry")
        return False
    if o.get("status") == "cannot":
        if not dry:
            co.close(seat, step["n"], cwd=CURATOR_CWD, note="rlz_chain: cannot -> skipped")
            step.update(status="skipped", reason=str(ans.get("reason") or "")[:300], at=_now(), ended="cannot")
        log.append(f"{seat}#{step['n']} cannot -> skipped")
        return True
    if o.get("status") == "done":
        after = rs_lines(seat)
        shas = [e.split(":", 1)[1] for e in ans.get("evidence") or [] if str(e).startswith("commit:")]
        missing = [s for s in shas if not on_remote(seat, s)]
        base = step.get("baseline")
        why = []
        if after is None or base is None or after <= base:
            why.append(f"rs_lines {base} -> {after}, not up")
        if not shas:
            why.append("no commit:<sha> evidence")
        if missing:
            why.append(f"not on a remote branch: {', '.join(missing)}")
        if not why:
            why += point5(seat, shas)
        if why:
            if not dry:
                co.reopen(seat, step["n"], cwd=CURATOR_CWD, note="rlz_chain acceptance failed: " + "; ".join(why))
                step["rejects"] = step.get("rejects", 0) + 1
            log.append(f"{seat}#{step['n']} rejected: {'; '.join(why)}")
            return False
        lg = lean_gate(d, seat, step, shas, now)
        if lg["state"] == "wait":
            log.append(f"{seat}#{step['n']} lean gate waits: {'; '.join(lg['why'])}")
            return False
        if lg["state"] == "reject":
            if not dry:
                co.reopen(seat, step["n"], cwd=CURATOR_CWD,
                          note="rlz_chain Lean gate failed: " + "; ".join(lg["why"]))
                step["rejects"] = step.get("rejects", 0) + 1
            log.append(f"{seat}#{step['n']} rejected (lean): {'; '.join(lg['why'])}")
            return False
        cert = f"; lean {lg['files']} file(s) MATCH cert sha256:{lg['cert']}" if lg.get("cert") else ""
        if not dry:
            co.close(seat, step["n"], cwd=CURATOR_CWD, note=f"rlz_chain accepted: rs_lines {base} -> {after}{cert}")
            step.update(status="accepted", after=after, commits=shas, at=_now())
            if lg.get("cert"):
                step["lean_cert"] = lg["cert"]
            fs = f1s_state(seat)
            step["f1s_at_accept"] = {"weightM": fs["weightM"], "top": fs["top"], "pool": fs["pool"]}
            step["residue_at_accept"] = residue(seat)
        log.append(f"{seat}#{step['n']} accepted rs_lines {base} -> {after}{cert}")
        return True
    if o.get("status") == "closed":   # closed by hand: take its word
        if not dry:
            step.update(status="accepted", after=rs_lines(seat), at=_now(), reason="closed outside rlz_chain")
        log.append(f"{seat}#{step['n']} closed by hand -> accepted")
        return True
    # still open: physical-time checks
    owner = (o.get("owner") or {})
    if not owner:
        if now - _epoch(o.get("reopened_at") or step.get("issued_at")) > CLAIM_WAIT_S:
            if not dry:
                step.update(status="skipped", reason="nobody claimed it (no chat in that seat)", at=_now())
            log.append(f"{seat}#{step['n']} unclaimed {CLAIM_WAIT_S // 60} min -> skipped (order stays open)")
            return True
        return False
    # Progress = rs_lines grew. A commit is not progress: the idle sweeper auto-commits every cwd every ~20 min.
    seen = max(_epoch(owner.get("at")), _epoch(o.get("reopened_at")), _epoch(step.get("nudged_at")),
               _epoch(step.get("progress_at")))
    if now - seen > STALL_S:
        cur = rs_lines(seat)
        if cur is not None and cur > max(step.get("last_rs") or 0, step.get("baseline") or 0):
            if not dry:
                step.update(last_rs=cur, progress_at=_now())
            log.append(f"{seat}#{step['n']} progressing rs_lines {cur}")
            return False
        if step.get("nudges", 0) >= MAX_NUDGES:
            if not dry:
                step.update(status="skipped", reason=f"silent after {MAX_NUDGES} nudges", at=_now())
            log.append(f"{seat}#{step['n']} silent -> skipped")
            return True
        if not dry:
            co.reopen(seat, step["n"], cwd=CURATOR_CWD,
                      note=f"rlz_chain: 已 {int((now - seen) // 3600)} 小時 rs_lines 沒有增加也沒有回覆；請繼續，或 answer --cannot 讓接力往下走")
            step["nudges"] = step.get("nudges", 0) + 1
            step["nudged_at"] = _now()
        log.append(f"{seat}#{step['n']} nudged ({step.get('nudges')})")
    return False


def _head(seat: str) -> str:
    return _run(["git", "-C", str(HUB / seat), "rev-parse", "HEAD"], timeout=60).strip()


_MECHANICAL_END = ("nobody claimed", "silent", "order #", "issue failed", "curator seat", "role refusal", "revived")


def _own_answer(step: dict) -> bool:
    """True when the step finished on the seat's own `cannot` ("nothing left"), not on a mechanical end."""
    if step.get("ended"):
        return step["ended"] == "cannot"
    why = str(step.get("reason") or "")
    return bool(why.strip()) and not step.get("self") and not why.startswith(_MECHANICAL_END)


def _revive(d: dict, seat: str, step: dict, log: list, dry: bool, now: float) -> None:
    """Bring a finished pool seat back (see REVIVE_S). Measures only when HEAD moved since the last look."""
    head = _head(seat)
    if head and head != step.get("revive_head"):
        cur = rs_lines(seat)
        if not dry:
            step["revive_head"] = head
        base = step.get("baseline")
        if cur is not None and base is not None and cur > base and on_remote(seat, head):
            if not dry:
                step.update(status="accepted", after=cur, commits=[head[:12]], at=_now(),
                            reason=f"revived: rs_lines {base} -> {cur}, HEAD {head[:7]} on a remote")
            log.append(f"{seat}#{step.get('n')} revived -> accepted rs_lines {base} -> {cur}")
            return
    why = str(step.get("reason") or "")
    if (why.startswith("nobody claimed") or why.startswith("silent")) and now - _epoch(step.get("at")) > REVIVE_S:
        if not dry:
            step["status"] = "retry"
        log.append(f"{seat}#{step.get('n')} {why.split(' (')[0]} {REVIVE_S // 3600} h ago -> re-issue")
        return
    # "not yet" is a deferral, not a "nothing left": the round was never read, so it is owed again (bounded).
    if (why.lower().startswith("not yet") and now - _epoch(step.get("at")) > REVIVE_S
            and step.get("defers", 0) < MAX_DEFERS):
        if not dry:
            step["defers"] = step.get("defers", 0) + 1
            step["status"] = "retry"
        log.append(f"{seat}#{step.get('n')} deferred (\"not yet\") {REVIVE_S // 3600} h ago -> re-issue")
        return
    base = step.get("baseline")
    spent =(d.get("second_reader") or {}).get(seat)
    if (_own_answer(step) and now - _epoch(step.get("at")) > SECOND_READER_S
            and not (spent and spent.get("base") == base)):
        if not dry:
            d.setdefault("second_reader", {})[seat] = {"base": base, "at": _now(), "reason": why[:400]}
            step["status"] = "retry"
        log.append(f'{seat}#{step.get("n")} own "nothing left" -> second reader round')


def _pool_tick(d: dict, pool: list, log: list, dry: bool, now: float) -> None:
    room = None
    spaced = False
    for seat in pool:
        step = d["steps"].get(seat)
        was_finished = bool(step) and step.get("status") == "finished"   # not one that finished in this tick
        if step and step.get("status") == "open":
            o = _find(seat, step["n"])
            if o is None:
                step.update(status="finished", reason=f"order #{step['n']} missing", at=_now())
                continue
            _judge(d, seat, step, o, log, dry, now)
            if step.get("status") == "skipped":           # cannot / silent / unclaimed = this seat ran out
                step["status"] = "finished"
        step = d["steps"].get(seat)
        if was_finished and step.get("status") == "finished":
            _revive(d, seat, step, log, dry, now)
    # Every seat is judged first; the starts come after, longest wait first. With one start per REPEL_S, list order
    # gave an early seat repeat slots while a later one starved (2026-12-01: ai_nuwa waited 58 min, 00:04:38 to
    # 01:02:02, while ai_ut was issued twice). A seat's wait begins at the tick that first finds it without a round.
    since = d.get("pool_wait") or {}
    waiting = []
    for i, seat in enumerate(pool):
        step = d["steps"].get(seat)
        if step is None or step.get("status") in ("accepted", "retry"):
            began = float(since.get(seat) or 0) or now
            since[seat] = began
            waiting.append((began, i, seat))
    since = {seat: began for began, _, seat in waiting}   # a seat that left the queue any other way starts a new wait later
    for _, _, seat in sorted(waiting):
        wait = REPEL_S - (now - float(d.get("last_issue_at") or 0))
        if wait > 0:                                      # repel: one start per REPEL_S, the rest wait a tick
            if not spaced:
                log.append(f"pool spaced: next start in {wait:.0f}s")
                spaced = True
            continue
        if room is None:
            room = admit()
            if not room[0]:
                log.append(f"pool held: {room[1]}")
        if room[0]:
            _start(d, seat, log, dry, pool)
            if (d["steps"].get(seat) or {}).get("status") == "skipped":
                d["steps"][seat]["status"] = "finished"
                since.pop(seat, None)
            elif not dry:
                d["last_issue_at"] = now
                d["issues"] = (d.get("issues", []) + [now])[-40:]
                since.pop(seat, None)
    if not dry:
        d["pool_wait"] = since


# ---- residue lane (operator 2026-11-29 「將以上流程技能化且可平行 再依照算力讓各cwd開始照做…依照各cwd影響最小的時候來運行」) ----
# The port relay ends when every seat is final, but worktrees, stray files and dead code keep growing. This lane
# runs the cleanup round on its own, several seats side by side: lanes = power headroom (lanes()), a seat is
# picked only while it is quiet (no chat wrote for QUIET_S, no claimed order, no open port round), quietest first,
# one start per REPEL_S. Acceptance is the re-measured score going down. Skill: fleet-skills/f1s-rlz.
RESIDUE_TITLE = "F1S-RLZ cleanup (residue metric)"
RESIDUE_TTL_S = 6 * 3600          # how long one measurement of an idle seat is trusted
RESIDUE_COOLDOWN_S = 24 * 3600    # an accepted seat with residue left gets its next round a day later
RESIDUE_BACKOFF_S = 7 * 86400     # cannot / stuck / unclaimed: ask again in a week
QUIET_S = 20 * 60
LANE_W = 40.0
RESIDUE_MAX_LANES = 4
UNTRACKED_MIN = 20                # a handful of untracked files is normal work in progress
FORCED_LANES = 3                  # operator-ordered rounds (residue start): at least this many side by side under POOL_ADMIT_W
PROJECTS = Path.home() / ".claude" / "projects"


def residue_score(r: dict | None, floor: int = UNTRACKED_MIN) -> int | None:
    """One number a round must lower. None = nothing could be measured."""
    if not r:
        return None
    vals = [r.get(k) for k in ("worktrees_safe", "worktrees_orphan", "dead", "duplicates", "retired", "born")]
    un = r.get("untracked")
    tgt = r.get("target_mb")
    if un is None and not tgt and all(v is None for v in vals):
        return None
    return sum(v or 0 for v in vals) + (un if un and un > floor else 0) + (tgt // 100 if tgt else 0)   # 1 point per 100 MB of local build output


def seat_idle_s(seat: str, now: float) -> float:
    """Seconds since any conversation of the seat (its worktree chats too) last wrote; no chat at all = inf."""
    slug = "C--ai-workspace-" + seat.replace("_", "-")
    newest = 0.0
    try:
        dirs = [x for x in PROJECTS.iterdir() if x.name == slug or x.name.startswith(slug + "--")]
    except OSError:
        return float("inf")
    for dd in dirs:
        try:
            for f in dd.iterdir():
                if f.suffix == ".jsonl":
                    newest = max(newest, f.stat().st_mtime)
        except OSError:
            continue
    return now - newest if newest else float("inf")


def lanes() -> tuple[int, str]:
    """How many cleanup rounds the box carries now: one per LANE_W of headroom under POOL_ADMIT_W."""
    ok, why = admit()
    if not ok:
        return 0, why
    try:
        w = float(why.split()[2])
    except (IndexError, ValueError):
        return 1, why
    return max(1, min(RESIDUE_MAX_LANES, int((POOL_ADMIT_W - w) // LANE_W) + 1)), why


FORCED_BLOCK = """Operator 2026-11-29 原話（這張令是 operator 親自要求的，不等 cwd 安靜、不等冷卻）：「你給我去各cwd用的提示詞我要他們重新整理目前狀態並依照你給的f1s/rlz去刪掉垃圾檔案 確保省token去整理各自的cwd」。
這一輪未追蹤檔案不設 20 個的門檻：每一個 `??` 都算分、都要歸類。

先重新整理目前狀態（一個指令，零模型呼叫）：`python C:/ai_workspace/_skill/engines/goal_compact.py park {seat}`。手上有做到一半的工作就先提交或在 park 裡寫清楚，再開始清理；清理不得動到進行中的修改。

省 token 的做法（必守）：
- 只讀下面三個零模型指令的輸出來決定動哪些檔案，不逐檔打開內容、不做全庫瀏覽；要判斷一個檔案有沒有人用，用 Grep 搜名稱，不 Read 全檔。
- 歸類與搬檔交給 Agent 子代理（Sonnet），一個單位一個；主對話只收各子代理的一行結果與前後數字。
- 對話已超過 150K 就先照 rollover 指示換到乾淨對話再做，不要在肥對話裡跑這一輪。
- 回報只寫 answer 的 --note 那一行與 commit sha，不寫摘要文件、不新開 .md/.json。

"""


def residue_prompt(seat: str, r: dict, score: int, forced: bool = False) -> str:
    gate = f"C:/ai_workspace/ai_darkhero/rust/target/deploy/tray.exe load-grant run --owner {seat}/rlz --step 40 -- <cmd>"
    return f"""【F1S 校正令 {seat} F1S-RLZ 清理輪 — 由你這個主對話主導，做法見技能 f1s-rlz】

Operator 2026-11-29 原話：「如何處理無用worktree 廢檔案 無用程式碼的問題 嚴格講RLZ的過程就可以順便處理掉」、「將以上流程技能化且可平行 再依照算力讓各cwd開始照做」。
{FORCED_BLOCK.format(seat=seat) if forced else f"這張令由 rlz_chain.py 在 {seat} 沒有對話在動、電腦有餘裕的時候自動發出；同時間別的 cwd 也在跑自己的清理輪。" + chr(10)}
{_residue_block(seat, r)}
指標：殘留分數＝可安全清的 worktree＋殘留資料夾＋無人呼叫的函式＋重複函式組數＋就地退役的資料夾與備份副本＋每次執行都生新檔、沒人讀的檔案家族數（寫入端沒修，數字不會降）＋{"未追蹤檔案個數" if forced else f"（未追蹤檔案超過 {UNTRACKED_MIN} 個時的個數）"}，發令時 {score}。驗收＝你 answer 之後 rlz_chain 重量一次，分數必須比 {score} 低；有 commit:<sha> 的話必須已在 remote。

做法（四件事互不相干，各開一個本對話的 Agent 子代理同一波平行做，主對話只整合與驗收；這些是短工作，不必開子對話）：
A. worktree：`python C:/ai_workspace/_skill/engines/fleet-hygiene.py fleet` 列出的 stale（已併入、乾淨、超過 7 天、沒有活的鎖）與 orphan 才動，整個資料夾搬到 `C:/ai_workspace/_delete/<日期>-worktrees/` 後 `git worktree prune`。有未提交修改、未併入 commit 或還有對話在用的，一個都不動，路徑寫進 --note。
B. 未追蹤檔案：`git status --porcelain -- .` 的 `??` 逐項歸類——要留的程式／資料就 commit；執行期產物寫進 .gitignore；其餘搬到 `C:/ai_workspace/_delete/<日期>-{seat}-residue/`。
C. 死碼與重複：`python C:/ai_workspace/_skill/engines/f1s_prune.py scan --cwd C:/ai_workspace/{seat}` 列的每一個，先全域搜尋名稱（字串呼叫、getattr、CLI 入口、排程、其他 cwd 的 import），確定沒人用才刪，連同只測它的測試；重複函式留一份、其餘改 import。改完跑 {seat} 自己的測試，綠燈才提交。做完重跑一次 scan，讓數字更新。
D. 就地退役（operator 2026-11-29「為什麼有那麼多留不會再去運作的垃圾檔案習慣」）：上面列的每個 _old／_bak／_archive／_frames 資料夾與 .bak／.orig／.MIGRATED-bak 副本，整個搬到 `C:/ai_workspace/_delete/<日期>-{seat}-residue/`（git 追蹤的就 `git rm` 後提交，git 歷史就是備份）。接著全域搜尋是哪段程式或哪個習慣寫出它們（Grep `_old|_bak|.bak|_frames`）：把引擎裡「過期就搬 _old」「改之前先留 .bak」的分支連同只測它的斷言一起拿掉，改成直接覆寫同名檔；中間檔（影格、裁切、試跑輸出）改寫到 %TEMP%。只搬不修寫入端，下一輪數字會回來。
規則：一律搬到 `_delete/`，不永久刪除；重工作（大型 pytest、build）包 `{gate}`，同時間只跑一個；A770 負載先經 load_grant；前景必須順暢。用 git_smart 提交並推送。

開始前 `python C:/ai_workspace/_skill/engines/curator_orders.py claim {seat} <n>`。
做完：`python C:/ai_workspace/_skill/engines/curator_orders.py answer {seat} <n> [--evidence commit:<sha> ...] --note "worktree <前>-><後>; untracked <前>-><後>; dead <前>-><後>; duplicates <前>-><後>; retired <前>-><後>（拿掉的寫入分支：檔案:函式）; born <前>-><後>（修掉的寫入端：檔案:函式，或讀它的程式）; 沒動的 worktree 與原因"`。
真的沒有可清的（列出的每一項都有人在用）就 `--cannot "<逐項原因>"`，一週後才會再問。
"""


LEDGER_WAIT = "waiting for f1s_reuse ledger refresh"
LEDGER_FALLBACK_S = 26 * 3600     # a ledger still stale this long after the answer: judge on the other terms


def _ledger_mtime() -> float:
    try:
        return REUSE_LEDGER.stat().st_mtime
    except OSError:
        return 0.0


def _ledger_gate(st: dict, since: float, now: float, log: list, seat: str, dry: bool) -> str:
    """A full f1s_reuse tick walks the disk (155 s wall on darkhero, 2026-11-30), so the judge never runs one: it defers until
    f1s_reuse's own tick rewrites the ledger. 'ok' = judge on the ledger as it is; 'wait' = it predates the answer (round deferred, no reject); 'fallback' = it is
    still stale LEDGER_FALLBACK_S after the answer, judge on the other terms. Only matters when the round started with
    born families to fix."""
    if not ((st.get("at_issue") or {}).get("born") or 0) or _ledger_mtime() >= since:
        st.pop("waiting", None)
        return "ok"
    if now - since > LEDGER_FALLBACK_S:
        st["waiting"] = "f1s_reuse ledger still stale 26 h after the answer: judged on the other terms (born term from issue)"
        return "fallback"
    if not dry:
        st["waiting"] = LEDGER_WAIT
    log.append(f"residue {seat}#{st.get('n', 'self')} {LEDGER_WAIT}")
    return "wait"


def _lane_judge(seat: str, st: dict, log: list, dry: bool, now: float) -> None:
    co = _orders()
    o = _find(seat, st["n"])
    if o is None:
        st.update(status="gone", at=_now())
        return
    ans = o.get("answer") or {}
    if o.get("status") == "cannot":
        if not dry:
            co.close(seat, st["n"], cwd=CURATOR_CWD, note="rlz_chain residue: cannot")
            st.update(status="cannot", reason=str(ans.get("reason") or "")[:300], at=_now())
        log.append(f"residue {seat}#{st['n']} cannot")
    elif o.get("status") == "done":
        gate = _ledger_gate(st, _epoch(ans.get("at")), now, log, seat, dry)
        if gate == "wait":
            return
        r = residue(seat)
        if gate == "fallback":
            r["born"] = (st.get("at_issue") or {}).get("born")
        after = residue_score(r, st.get("floor", UNTRACKED_MIN))
        shas = [e.split(":", 1)[1] for e in ans.get("evidence") or [] if str(e).startswith("commit:")]
        missing = [x for x in shas if not on_remote(seat, x)]
        why = []
        if after is None or after >= st["score"]:
            why.append(f"殘留分數 {st['score']} -> {after}，沒有下降")
            b0, b1 = (st.get("at_issue") or {}).get("born"), r.get("born")
            if b0 and b1 is not None and b1 >= b0:
                why.append(f"產生廢檔的寫入端家族 {b0} -> {b1}，沒有下降（寫入端要修；f1s_reuse.py 帳本更新後才會量到）")
        if missing:
            why.append(f"not on a remote branch: {', '.join(missing)}")
        if not why:
            if not dry:
                co.close(seat, st["n"], cwd=CURATOR_CWD, note=f"rlz_chain residue accepted: {st['score']} -> {after}"
                         + (f" ({st['waiting']})" if gate == "fallback" else ""))
                st.update(status="accepted", after=after, at_accept=r, at=_now())
            log.append(f"residue {seat}#{st['n']} accepted {st['score']} -> {after}")
        elif st.get("rejects", 0) + 1 >= MAX_NUDGES:
            if not dry:
                co.close(seat, st["n"], cwd=CURATOR_CWD, note="rlz_chain residue: " + "; ".join(why))
                st.update(status="stuck", reason="; ".join(why), after=after, at=_now())
            log.append(f"residue {seat}#{st['n']} stuck: {'; '.join(why)}")
        else:
            if not dry:
                co.reopen(seat, st["n"], cwd=CURATOR_CWD, note="rlz_chain residue acceptance failed: " + "; ".join(why))
                st["rejects"] = st.get("rejects", 0) + 1
            log.append(f"residue {seat}#{st['n']} rejected: {'; '.join(why)}")
    elif o.get("status") == "closed":
        if not dry:
            st.update(status="accepted", after=residue_score(residue(seat)), at=_now(), reason="closed outside rlz_chain")
    elif st.get("status") != "unclaimed" and not o.get("owner") and now - _epoch(o.get("reopened_at") or st.get("issued_at")) > 4 * CLAIM_WAIT_S:
        if not dry:                                   # the order stays open for a chat that shows up later
            st.update(status="unclaimed", at=_now())
        log.append(f"residue {seat}#{st['n']} unclaimed -> lane freed")


def _lane_self_judge(seat: str, st: dict, log: list, dry: bool, now: float) -> None:
    """The curator seat's own cleanup round (no order exists for it): accepted the same way, when the re-measured score drops."""
    if now - float(st.get("checked") or 0) < RESIDUE_TTL_S:
        return
    gate = _ledger_gate(st, _epoch(st.get("issued_at")), now, log, seat, dry)
    if gate == "wait":
        return
    r = residue(seat)
    if gate == "fallback":
        r["born"] = (st.get("at_issue") or {}).get("born")
    after = residue_score(r, st.get("floor", UNTRACKED_MIN))
    if not dry:
        st["checked"] = now
    if after is not None and after < st["score"]:
        if not dry:
            st.update(status="accepted", after=after, at_accept=r, at=_now())
        log.append(f"residue {seat} (self-run) accepted {st['score']} -> {after}")


def _lane_seen(d: dict, seat: str, now: float) -> dict:
    seen = d.setdefault("residue_seen", {}).get(seat)
    if not seen or now - float(seen.get("at") or 0) > RESIDUE_TTL_S:
        r = residue(seat)
        seen = {"at": now, "r": r, "score": residue_score(r)}
        d["residue_seen"][seat] = seen
    return seen


def _lane_due(d: dict, seat: str, now: float) -> str:
    """'' when the seat may get a cleanup round now, else why not."""
    step = d["steps"].get(seat) or {}
    if step.get("status") in ("open", "retry"):
        return "port round open"
    st = d.get("residue", {}).get(seat) or {}
    if st.get("status") == "open":
        return f"cleanup #{st.get('n')} open"
    if st.get("status") == "self":
        return "curator self-run open"
    curator_stale = seat == _curator_seat() and str(st.get("reason") or "").startswith("issue failed")   # self-run replaced that path
    if st and not curator_stale:
        # an order nobody claimed, on a seat over the untracked threshold, is asked again after a day, not a week (2026-11-30)
        dirty = st.get("status") == "unclaimed" and (st.get("score") or 0) >= UNTRACKED_MIN
        gap = RESIDUE_COOLDOWN_S if st.get("status") == "accepted" or dirty else RESIDUE_BACKOFF_S
        left = gap - (now - _epoch(st.get("at")))
        if left > 0:
            return f"{st.get('status')}, next in {left / 3600:.0f} h"
    idle = seat_idle_s(seat, now)
    if idle < QUIET_S:
        return f"chat active {idle / 60:.0f} min ago"
    try:
        if any(o.get("owner") for o in _orders().open_orders(seat)):
            return "working on a claimed order"
    except Exception:  # noqa: BLE001 - an unreadable order file is not a reason to wake the seat
        return "orders unreadable"
    return ""


def _residue_tick(d: dict, log: list, dry: bool, now: float) -> None:
    if not d.get("residue_enabled", True):
        return
    lane = d.setdefault("residue", {})
    d.setdefault("residue_seen", {})
    forced = [s for s in d.get("residue_forced") or [] if s]
    seats = list(dict.fromkeys([s for s in d.get("residue_seats") or d["chain"] if s] + forced + list(lane)))
    for seat in seats:
        cur = lane.get(seat) or {}
        if seat == _curator_seat() and str(cur.get("reason") or "").startswith("issue failed") and not dry:
            lane.pop(seat, None)                       # pre-self-run record: the curator takes no order; re-measure it now
            _lane_seen(d, seat, now)
        if (lane.get(seat) or {}).get("status") in ("open", "unclaimed"):   # unclaimed = open order a chat may still claim
            _lane_judge(seat, lane[seat], log, dry, now)
        elif (lane.get(seat) or {}).get("status") == "self":
            _lane_self_judge(seat, lane[seat], log, dry, now)
    running = sum(1 for s in seats if (lane.get(s) or {}).get("status") == "open")
    if now - float(d.get("last_issue_at") or 0) < REPEL_S:
        return
    # operator-ordered rounds first, in the order given: no quiet / cooldown / claimed-order wait, only a round of its
    # own already open (cleanup or port) holds a seat back
    ready = [s for s in forced if (lane.get(s) or {}).get("status") != "open"
             and (d["steps"].get(s) or {}).get("status") not in ("open", "retry")]
    is_forced = bool(ready)
    cand = []
    for seat in ([] if is_forced else seats):
        if _lane_due(d, seat, now):
            continue
        seen = _lane_seen(d, seat, now)
        if seen.get("score"):
            cand.append((-seat_idle_s(seat, now), -seen["score"], seat))
    if not cand and not is_forced:
        return
    room, why = lanes()
    if is_forced and room:
        room = max(room, FORCED_LANES)
        # an order nobody has claimed yet puts no load on the box: only rounds a chat is working on fill the room
        running = sum(1 for s in seats if (lane.get(s) or {}).get("status") == "open"
                      and (_find(s, lane[s]["n"]) or {}).get("owner"))
    if running >= room:
        log.append(f"residue held: {running} running, room for {room} ({why})")
        return
    seat = ready[0] if is_forced else sorted(cand)[0][2]
    floor = 0 if is_forced else UNTRACKED_MIN
    r = residue(seat)                                  # fresh number at issue, not the cached one
    score = residue_score(r, floor)
    if not score:
        d["residue_seen"][seat] = {"at": now, "r": r, "score": score}
        if is_forced and not dry:
            d["residue_forced"] = [s for s in forced if s != seat]
            log.append(f"residue {seat}: nothing measured to clean, no order sent")
        return
    if dry:
        log.append(f"would start residue {seat} (score {score}, lane {running + 1}/{room})")
        return
    if seat == _curator_seat():                        # no order for the curator: record the round, it runs it itself
        lane[seat] = {"status": "self", "score": score, "at_issue": r, "issued_at": _now(), "checked": now,
                      "round": int((lane.get(seat) or {}).get("round") or 0) + 1, "floor": floor}
        if is_forced:
            d["residue_forced"] = [s for s in forced if s != seat]
        d["residue_seen"].pop(seat, None)
        log.append(f"residue {seat} (curator) self-run recorded, score {score}")
        return
    co = _orders()
    for o in co.open_orders(seat):
        if str(o.get("title", "")) == RESIDUE_TITLE:
            co.close(seat, o["n"], cwd=CURATOR_CWD, note="superseded by rlz_chain residue")
    try:
        o = co.issue(seat, RESIDUE_TITLE, residue_prompt(seat, r, score, forced=is_forced), cwd=CURATOR_CWD, station=True)
    except Exception as exc:  # noqa: BLE001
        lane[seat] = {"status": "stuck", "reason": f"issue failed: {exc}", "at": _now()}
        log.append(f"residue {seat} issue failed: {exc}")
        if is_forced:                                   # a seat that cannot take an order must not block the queue
            d["residue_forced"] = [s for s in forced if s != seat]
        return
    lane[seat] = {"status": "open", "n": o["n"], "score": score, "at_issue": r, "issued_at": o["issued_at"],
                  "round": int((lane.get(seat) or {}).get("round") or 0) + 1, "floor": floor}
    if is_forced:
        d["residue_forced"] = [s for s in forced if s != seat]
    d["last_issue_at"] = now
    d["residue_seen"].pop(seat, None)
    log.append(f"residue {seat}#{o['n']} issued (score {score}, lane {running + 1}/{room})")


def residue_status(now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    d = load()
    room, why = lanes()
    forced = [s for s in d.get("residue_forced") or [] if s]
    out = [f"residue lane: room for {room} ({why}); enabled={d.get('residue_enabled', True)}; operator-ordered queue: {' '.join(forced) or '-'}"]
    for seat in dict.fromkeys([s for s in d.get("residue_seats") or d["chain"] if s] + forced + list(d.get("residue", {}))):
        st = d.get("residue", {}).get(seat) or {}
        seen = d.get("residue_seen", {}).get(seat) or {}
        idle = seat_idle_s(seat, now)
        out.append(f"{seat:14s} {st.get('status', '-'):9s} #{st.get('n', '-')!s:4s} score {st.get('score')} -> {st.get('after')} "
                   f"seen {seen.get('score')} idle {'-' if idle == float('inf') else f'{idle / 60:.0f}m'} | {_lane_due(d, seat, now) or 'due'}"
                   + (f" | {st['waiting']}" if st.get("waiting") else "")
                   + (f" | {str(st['reason'])[:90]}" if st.get("reason") and st.get("status") in ("stuck", "cannot") else ""))
    return out


def tick(dry: bool = False, now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    log: list[str] = []
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            if time.time() - LOCK.stat().st_mtime < LOCK_STALE_S:
                return ["busy"]
            LOCK.unlink()
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:
            return ["busy"]
    os.close(fd)
    try:
        if not dry:
            try:                                  # the 15-minute resource monitor rides this tick
                import f1s_resource
                f1s_resource.snap()
            except Exception as exc:  # noqa: BLE001 - the monitor must never stop the relay
                log.append(f"resource snap error: {exc}")
        d = load()
        if not d.get("enabled", True):
            return ["disabled"]
        pool = [s for s in d.get("pool", POOL) if s]
        # Chain seats outside the pool that finished on their own "nothing left" (or already spent a second reader)
        # ride the pool lane too, so the same revive / REPEL_S / admit() rules reach them.
        pool += [s for s in d["chain"] if s not in pool and s in d["steps"]
                 and (((d["steps"][s].get("status") == "finished") and _own_answer(d["steps"][s]))
                      or s in (d.get("second_reader") or {}))]
        _pool_tick(d, pool, log, dry, now)
        pool_busy = any((d["steps"].get(s) or {}).get("status") != "finished" for s in pool)
        for _ in range(len(d["chain"])):          # an accepted step starts the next one in the same tick
            seat = next((s for s in d["chain"] if s not in pool
                         and d["steps"].get(s, {}).get("status") not in FINAL), None)
            if seat is None:
                log.append("chain finished")
                break
            step = d["steps"].get(seat)
            if not step:
                if pool_busy:                     # the chain waits for the pool: RLZ load stays bounded
                    break
                _start(d, seat, log, dry)
                if dry or d["steps"].get(seat, {}).get("status") != "skipped":
                    break
                continue
            o = _find(seat, step["n"])
            if o is None:
                step.update(status="skipped", reason=f"order #{step['n']} missing", at=_now())
                continue
            if not _judge(d, seat, step, o, log, dry, now):
                break
        try:
            _residue_tick(d, log, dry, now)
        except Exception as exc:  # noqa: BLE001 - the cleanup lane must never stop the relay
            log.append(f"residue lane error: {exc}")
        if not dry:
            try:
                woke = _orders().nudge_unclaimed(now)
            except Exception:  # noqa: BLE001 - the relay still ticks; the curator's UNCLAIMED line still names it
                woke = []
            if woke:
                log.append("woke unclaimed: " + ", ".join(woke[:8]))
                try:                                        # a seat with no waiting chat hears no wake: hand one to a station
                    import f1s_live
                    handed = _orders().station_unheard(woke, now, f1s_live.spawn_station)
                except Exception:  # noqa: BLE001
                    handed = None
                if handed:
                    log.append(f"station took {handed} (no waiting chat in that seat)")
        if not dry and log:
            d.setdefault("log", [])
            keep = [x for x in log if x != "chain finished" or not (d["log"] and d["log"][-1].endswith(" chain finished"))]
            d["log"] = (d["log"] + [f"{_now()} {x}" for x in keep])[-40:]   # a finished relay says so once, not every tick
        if not dry:
            d["ticked"] = _now()
            save(d)
    finally:
        try:
            LOCK.unlink()
        except OSError:
            pass
    return log


def curator_line() -> str:
    d = load()
    if not d["steps"] or not d.get("enabled", True):
        return ""
    pool = d.get("pool", POOL)
    cur = next((s for s in d["chain"] if s not in pool and d["steps"].get(s, {}).get("status") not in FINAL), None)
    acc = [s for s in d["chain"] if d["steps"].get(s, {}).get("status") == "accepted"]
    skip = [f"{s}({d['steps'][s].get('reason', '')[:40]})" for s in d["chain"] if d["steps"].get(s, {}).get("status") == "skipped"]
    head = f"RLZ CHAIN — 自動接力（rlz_chain.py，事件＋每 {TICK_EVERY_S // 60} 分）：已驗收 {len(acc)}/{len(d['chain'])}"
    if cur:
        st = d["steps"].get(cur) or {}
        head += f"；目前 {cur}" + (f"#{st['n']} 基準 rs_lines {st.get('baseline')}，催促 {st.get('nudges', 0)}" if st.get("n") else "（待發令）")
    else:
        head += "；接力結束"
    if skip:
        head += "；跳過：" + "、".join(skip)
    if pool:
        def _p(s):
            st = d["steps"].get(s) or {}
            done = len(d.get("rounds", {}).get(s, []))
            cur_ = f"#{st['n']} r{st.get('round', '?')}" if st.get("status") == "open" else ""
            return f"{s} {st.get('status', '-')}{cur_} 驗收{done}輪"
        head += "；平行池（主鏈等它跑完）：" + "、".join(_p(s) for s in pool)
        import spacing  # noqa: PLC0415
        c = spacing.clump_share(d.get("issues", []))
        if c is not None:
            head += f"；起跑擠在一起 {c:.0%}（Poisson {spacing.poisson_cdf():.0%}、GUE {spacing.gue_cdf():.0%}，每 {REPEL_S}s 一個）"
    return head + "。不需手動交棒。"


def status() -> int:
    d = load()
    for s in d["chain"]:
        st = d["steps"].get(s) or {}
        print(f"{s:14s} {st.get('status', '-'):9s} #{st.get('n', '-')!s:4s} rs {st.get('baseline')} -> {st.get('after')} "
              f"{st.get('reason', '')[:60]}")
    print("pool: " + (", ".join(f"{s} r{(d['steps'].get(s) or {}).get('round', '-')} rounds_done={len(d.get('rounds', {}).get(s, []))}"
                                 for s in d.get("pool", POOL)) or "-"))
    for x in d.get("log", [])[-5:]:
        print("  " + x)
    return 0


def seed(specs: list[str]) -> int:
    d = load()
    for spec in specs:
        parts = spec.split(":")
        if parts[1] == "accepted":
            d["steps"][parts[0]] = {"status": "accepted", "at": _now(), "reason": "seeded (done by hand)"}
        else:
            d["steps"][parts[0]] = {"status": "open", "n": int(parts[1]), "baseline": int(parts[2]),
                                    "issued_at": _now(), "nudges": 0}
    save(d)
    return status()



def reissue(seats: list[str] | None = None) -> list[str]:
    """Re-send every open RLZ order (or `seats`) with the current prompt, same round, baseline and base_sha kept."""
    for _ in range(120):                         # same lock as tick: a concurrent tick must not issue a twin order
        try:
            os.close(os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            if time.time() - LOCK.stat().st_mtime >= LOCK_STALE_S:
                LOCK.unlink(missing_ok=True)
            else:
                time.sleep(1)
    else:
        return ["busy"]
    try:
        return _reissue(seats)
    finally:
        LOCK.unlink(missing_ok=True)


def _reissue(seats: list[str] | None) -> list[str]:
    d, log = load(), []
    pool = d.get("pool", POOL)
    for seat, step in list(d["steps"].items()):
        if step.get("status") != "open" or (seats and seat not in seats):
            continue
        keep = {k: step[k] for k in ("baseline", "base_sha", "round", "rejects") if k in step}
        step["status"] = "retry"
        _start(d, seat, log, False, pool if seat in pool else None)
        new = d["steps"].get(seat) or {}
        if new.get("status") == "open":
            new.update(keep)
            new["reissued_at"] = _now()
            log.append(f"{seat}#{step.get('n')} -> #{new['n']} reissued (round {new.get('round')})")
    save(d)
    return log


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    t = sub.add_parser("tick")
    t.add_argument("--dry-run", action="store_true")
    sub.add_parser("status")
    rz = sub.add_parser("residue")
    rz.add_argument("switch", nargs="?", choices=["on", "off", "start"])
    rz.add_argument("seats", nargs="*", help="with start: the seats to hand a cleanup round now; none = every seat with an order file")
    pl = sub.add_parser("pool")
    pl.add_argument("seats", nargs="*")
    ri = sub.add_parser("reissue")
    ri.add_argument("seats", nargs="*")
    s = sub.add_parser("seed")
    s.add_argument("specs", nargs="+")
    a = ap.parse_args(argv)
    if a.cmd == "tick":
        for x in tick(dry=a.dry_run):
            print(x)
        return 0
    if a.cmd == "residue":
        if a.switch == "start":
            d = load()
            every = sorted(p.stem for p in (HUB / "_registry" / "curator-orders").glob("*.json") if (HUB / p.stem).is_dir()
                           and p.stem != Path(CURATOR_CWD).name)
            d["residue_forced"] = list(dict.fromkeys((d.get("residue_forced") or []) + (a.seats or every)))
            d["residue_enabled"] = True
            save(d)
        elif a.switch:
            d = load()
            d["residue_enabled"] = a.switch == "on"
            save(d)
        for x in residue_status():
            print(x)
        return 0
    if a.cmd == "pool":
        d = load()
        if a.seats:
            d["pool"] = [x for x in a.seats if x != "-"]
            save(d)
        print(" ".join(d.get("pool", POOL)) or "-")
        return 0
    if a.cmd == "reissue":
        for x in reissue(a.seats or None):
            print(x)
        return 0
    if a.cmd == "seed":
        return seed(a.specs)
    return status()


if __name__ == "__main__":
    sys.exit(main())
