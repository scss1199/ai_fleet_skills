#!/usr/bin/env python3
"""Exit 0 when today (in --tz) is one of --days, else exit 1.

Usage: python date_gate.py [--days 1,2,21,22] [--tz Asia/Taipei] [--pref prefs.json]
--pref may hold {"run_days": [..]}; --days wins over --pref.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def tz_for(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=8))  # fallback fixed offset; edit for other zones


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", default="")
    ap.add_argument("--tz", default="UTC")
    ap.add_argument("--pref", default="")
    a = ap.parse_args()
    days: set[int] = set()
    if a.days:
        days = {int(x) for x in a.days.split(",") if x.strip()}
    elif a.pref and Path(a.pref).is_file():
        days = {int(x) for x in json.loads(Path(a.pref).read_text(encoding="utf-8")).get("run_days", [])}
    if not days:
        print("no run days configured", file=sys.stderr)
        return 1
    today = datetime.now(tz_for(a.tz)).day
    return 0 if today in days else 1


if __name__ == "__main__":
    raise SystemExit(main())
