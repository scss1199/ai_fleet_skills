"""Poll a live-OTP relay site (/api/otp) for an SMS code.

Operator posts the 6-digit code on <OTP_RELAY_BASE>/otp;
this script polls until a fresh code appears, consumes it, prints it
to stdout, and exits 0. Exits 2 on timeout.

Key: runtime/secrets/otp_agent_key.txt (gitignored) or OTP_AGENT_KEY env.

Usage:
  python scripts/otp_poll.py                 # wait up to 300 s
  python scripts/otp_poll.py --wait 600      # custom timeout
  python scripts/otp_poll.py --no-consume    # peek without consuming

Skill: otp-relay-handoff. Set OTP_RELAY_BASE and OTP_AGENT_KEY (or KEY_FILE).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request

BASE = os.environ.get("OTP_RELAY_BASE", "").rstrip("/")  # e.g. https://your-site.example
KEY_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "otp_agent_key.txt",  # gitignored; env var preferred
)


def agent_key() -> str:
    key = os.environ.get("OTP_AGENT_KEY", "").strip()
    if key:
        return key
    try:
        with open(KEY_FILE, encoding="ascii") as f:
            return f.read().strip()
    except OSError:
        sys.exit(f"no OTP_AGENT_KEY env and no key file at {KEY_FILE}")


def fetch(key: str, consume: bool) -> dict:
    url = f"{BASE}/api/otp" + ("?consume=1" if consume else "")
    req = urllib.request.Request(url, headers={"X-Otp-Key": key})
    with urllib.request.urlopen(req, timeout=15) as res:
        return json.load(res)


def otp_fresh(code: object, age: object, max_age: int) -> bool:
    """A code is usable when present and (age unknown or age <= max_age)."""
    return bool(code) and (age is None or age <= max_age)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--wait", type=int, default=300, help="max seconds to wait")
    ap.add_argument("--interval", type=float, default=4.0, help="poll interval s")
    ap.add_argument("--max-age", type=int, default=300,
                    help="reject codes older than this many seconds")
    ap.add_argument("--no-consume", action="store_true",
                    help="peek only; do not mark the code consumed")
    args = ap.parse_args()

    if not BASE:
        sys.exit("set OTP_RELAY_BASE")
    key = agent_key()
    deadline = time.monotonic() + args.wait
    while time.monotonic() < deadline:
        try:
            data = fetch(key, consume=not args.no_consume)
        except Exception as exc:  # noqa: BLE001 — keep polling through blips
            print(f"poll error: {exc}", file=sys.stderr)
            time.sleep(args.interval)
            continue
        code = data.get("code")
        age = data.get("age_s")
        if otp_fresh(code, age, args.max_age):
            print(code)
            return
        time.sleep(args.interval)
    print("timeout: no fresh OTP", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
