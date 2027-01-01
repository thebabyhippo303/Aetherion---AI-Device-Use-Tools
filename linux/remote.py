#!/usr/bin/env python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Relay a remote Linux host's MCP stdio over SSH and stage inline video clips locally."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

sys.path.append(str(Path(__file__).resolve().parents[1] / "common"))
from clip_relay import stage_reply


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    args = parser.parse_args()
    ssh = ["ssh"]
    if os.environ.get("AETHERION_CU_SSH_NO_CONFIG") == "1":
        ssh += ["-F", "/dev/null"]
    ssh += ["-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o",
            "ServerAliveInterval=20", "-o", "LogLevel=ERROR", "--", args.host,
            "AETHERION_CU_YDOTOOL_SOCKET=/run/aetherion-computer-use/ydotool.sock "
            "AETHERION_CU_CAPTURE_ORB=1 AETHERION_CU_INLINE_CLIP=1 exec ~/.local/bin/aetherion-computer-use"]
    with subprocess.Popen(ssh, stdout=subprocess.PIPE) as child:
        try:
            for raw in child.stdout:
                sys.stdout.buffer.write(stage_reply(raw))
                sys.stdout.buffer.flush()
        except (BrokenPipeError, KeyboardInterrupt):
            child.terminate()
        return child.wait()


if __name__ == "__main__":
    sys.exit(main())
