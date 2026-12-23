---
name: mtm-subtitle-two-phase
description: >-
  Two-phase Femdom/MGMQ subtitles: Phase1 seal JA SSOT (A770 STT + speaker + AV01/hohoj bible);
  Phase2 ZH .srt/.ass only. HubClock tick via theater_tick.exe. SEAL/AEX/MTM.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: hubclock
    token_budget: zero
    engine: ai_theater/rust/bin/theater_tick.exe
---

# mtm-subtitle-two-phase

> **2026-12-22:** the `ai_metadata/scripts/*.py` commands below no longer exist; subtitle work belongs to seat ai_theater (read its AGENTS.md for the current commands). The quality rules below still apply.

## Contract

1. **JA = sole truth** — `Q:\_subtitle\by_code\CODE.ja.srt` + `.ja.json` sealed (`phase1_sealed` + sha256)
2. **ZH = presentation** — `.srt` / `.ass` iterative; never overwrite JA
3. **Hardware** — A770 STT; A310 off (displays); CPU BelowNormal MT

## TR0 commands

```powershell
C:\ai_workspace\ai_theater\rust\bin\theater.exe status-table
C:\ai_workspace\ai_theater\rust\bin\subtitle_tick_gate.exe
C:\ai_workspace\ai_theater\rust\bin\theater_tick.exe tick --limit 2
python scripts/mtm_mgmq_xpu_queue.py --stt-only --from 170 --to 1
python scripts/mtm_mgmq_xpu_queue.py --mt-drain --from 170 --to 1
```

## HubClock (same fabric as P: library acq-tick)

- Rider id: `theater-subtitle-tick` @15m
- **Must sit in GUARD band** (near `metadata-tray-watchdog`, early in `hosts.json`) — end-of-list riders starve under `MAX_CONCURRENT=8`
- Gate exit 0 = has work; tick self-spawns `mtm_mgmq_xpu_queue.py`
- **JA-first:** tick uses `--stt-only` when `need_p1>0`; ZH via `--mt-drain` later / re-export anytime
- Order: `configs/subtitle_queue_order.json` — MegamiParadise (mo/sm) → QueenMistress (queen-road) → rest; bible from AV01/hohoj

```powershell
C:\ai_workspace\_skill\engines\register-rider.exe add HubClock theater-subtitle-tick ^
  "C:\ai_workspace\ai_theater\rust\bin\theater_tick.exe tick --limit 2" ^
  --cadence 15m ^
  --gate "C:\ai_workspace\ai_theater\rust\bin\subtitle_tick_gate.exe" ^
  --desc "Femdom JA seal STT first; ZH later; GUARD slot"
```

## Operator corrections 2026-10-31 (apply in every subtitle / video-cleanup session)

- **One colour, no gender labels** — every zh cue in the existing pink; speaker gender detection is too weak, a wrong label is worse than none (`C:\ai_workspace\ai_theater\rust\bin\theater.exe pink-all`). Subtitles sit at the **top** of the window (operator screenshot); Top placement, checked 11-04: the .ass writers already use Alignment=8 (`subtitle_polish.py` write_ass, `subtitle_speakers.py`), but the delivered pink .srt carries no `{n8}` so it sits wherever the player puts it, and `scripts/femdom_gender_subtitle.py` still writes Alignment=2 (bottom) Female/Other styles — never use that lane; top stays open until a delivered title renders at the top.
- **Address by register, not one word** — a woman is not always 女王; pick the zh form from how the Japanese line names/self-names her (姐姐 for the 姉-disciplines-弟 register, 本小姐, …) via `ai_theater/src/ai_theater/zh_enhance.py`. A literal mistranslation (pst-07 「鯛魚」) means the MT lane regressed: compare against the golden titles SALO-008 / 016 / 024 before shipping a batch.
- **Reuse before translating** — compilations (BEST / 総集編 / re-cut films) get their lines from the source films by audio cross-correlation (`rust/bin/theater.exe comp map|merge` / `comp-scan`); only uncovered spans are translated.
- **Re-encode never inflates or blurs** — cap video bitrate at the source's (CRF alone grew SALO-014 4.0 -> 4.65 Mbps), inpaint only text pixels in corner boxes (delogo smears), edge marquees become black strips; the studio's own logo (IPPA …) is not an ad and stays (`C:\ai_workspace\ai_theater\rust\bin\theater.exe cleanup-lane`).
- **No intermediate files** — only the final video + its subtitle exist in the library folder; no MIGRATED-bak, no work copies beside it. A work file is never born beside the media at all (moving it to `_delete` afterwards is still a broken promise, operator 2026-10-31/11-01): write .json/.npy/.wav/work copies to system temp or `Q:\_delete\_subtitle_work` and clear each item's leftovers in the step it completes; before calling a film done, its folder lists only `<stem>.<video ext>` + `<stem>.srt`.
- **Clean on P:, subtitle on Q:** (operator 2026-11-03 「在 P:\ 先搞定在移到 Q:\ 翻譯字幕」) — a download is renamed first (trailing 「的副本」 dropped), its ads and corner watermarks cut in place on P: with work files on the same volume (`P:\ai_download\_cleanup_work`, so the swap is a rename), and only the clean file moves to Q: for the subtitle phases; the two disks work in parallel and the work folder is removed whatever the result (`C:\ai_workspace\ai_theater\rust\bin\theater.exe cleanup-lane run`).

## Always on, no confirmation steps (ai_theater operator 2026-10-12/10-23)

- Subtitle conversion runs whenever no higher-priority load holds the box (A770-busy or a load_grant denial holds it; nothing else does); the pipeline has no "please confirm" step.
- Any claim that lanes are running, loaded or progressing cites a reading taken this turn (`ai_theater/runtime/subtitle_cpu_lanes.json`, the process list); without one it is UNKNOWN. Idle lanes with pending work are a bug to fix, not a status to report.

## Docs

- `docs/SUBTITLE-TWO-PHASE.md`
- `docs/SUBTITLE-XPU-BATCH.md`
