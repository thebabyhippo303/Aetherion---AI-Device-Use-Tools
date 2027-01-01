#!/usr/bin/python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Entry point that refreshes DBUS_SESSION_BUS_ADDRESS before launching server.py."""
import os
from pathlib import Path
import runpy

# A long-running client process can inherit an obsolete D-Bus GUID after a
# desktop re-login; the systemd user bus keeps the same socket path.
os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{os.getuid()}/bus"

runpy.run_path(str(Path.home() / ".local/lib/aetherion-computer-use/server.py"), run_name="__main__")
