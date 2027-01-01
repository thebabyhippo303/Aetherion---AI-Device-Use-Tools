#!/usr/bin/env python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""wincu_exception.py: manage a temporary client-side exception to a Windows host's quiet-hours guard.

A Windows host configured with headed_block quiet hours refuses input, window, and launch tools during those local intervals.
Grant or revoke a temporary exception (at most 24 hours) from the client host:
  wincu_exception.py on --machine workstation --reason "scheduled test run" --minutes 90 [--by admin]
  wincu_exception.py off --machine workstation
  wincu_exception.py status [--machine workstation]
The file is ~/.config/aetherion/<machine>-headed-exception.json; remote.py --guard <machine> attaches it to every call, and the
machine's agent checks it against its own clock and logs each use in its guard.log. Every change is logged here in
~/.local/state/aetherion/wincu-exceptions.log.
"""
import argparse
import datetime
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import remote  # noqa: E402

MAX_MINUTES = 24 * 60


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    on = sub.add_parser("on")
    on.add_argument("--machine", required=True)
    on.add_argument("--reason", required=True, help="short reason for the temporary exception")
    on.add_argument("--minutes", type=int, required=True)
    on.add_argument("--by", default=os.environ.get("AETHERION_OPERATOR", "admin"))
    off = sub.add_parser("off")
    off.add_argument("--machine", required=True)
    off.add_argument("--by", default=os.environ.get("AETHERION_OPERATOR", "admin"))
    st = sub.add_parser("status")
    st.add_argument("--machine")
    args = parser.parse_args(argv)

    if args.action == "on":
        if not args.reason.strip():
            raise SystemExit("--reason must say why")
        if not 1 <= args.minutes <= MAX_MINUTES:
            raise SystemExit(f"--minutes must be 1-{MAX_MINUTES}")
        now = time.time()
        data = {"machine": args.machine, "reason": args.reason.strip(), "expires_ms": int((now + args.minutes * 60) * 1000),
                "set_by": args.by, "set_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
        path = remote.exception_file(args.machine)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1) + "\n")
        tmp.replace(path)
        until = datetime.datetime.fromtimestamp(data["expires_ms"] / 1000).astimezone().isoformat(timespec="minutes")
        remote.log(f"{args.machine}: exception ON by {args.by} until {until}: {data['reason']!r}")
        print(f"{args.machine}: headed-hours exception on until {until} ({data['reason']})")
    elif args.action == "off":
        path = remote.exception_file(args.machine)
        existed = path.exists()
        path.unlink(missing_ok=True)
        remote.log(f"{args.machine}: exception OFF by {args.by}" + ("" if existed else " (none was set)"))
        print(f"{args.machine}: headed-hours exception off")
    else:
        machines = [args.machine] if args.machine else sorted(p.name[:-len("-headed-exception.json")] for p in remote.STATE.glob("*-headed-exception.json"))
        if not machines:
            print("no exception files")
        for m in machines:
            exc = remote.current_exception(m)
            if exc:
                until = datetime.datetime.fromtimestamp(exc["expires_ms"] / 1000).astimezone().isoformat(timespec="minutes")
                print(f"{m}: exception IN FORCE until {until}, set by {exc['set_by']}: {exc['reason']}")
            else:
                print(f"{m}: no exception in force")


if __name__ == "__main__":
    main()
