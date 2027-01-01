#!/bin/bash
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
# remote.sh USER@HOST — run the Aetherion Linux desktop MCP driver on a remote host over SSH stdio.
# Example: ./remote.sh user@example-host
# Pictures return inline and H.264 clips are staged locally via common/clip_relay.py.
# Set up the remote host first with desktop/install.sh (see README.md).
exec python3 "$(dirname -- "$0")/remote.py" "${1:?USER@HOST}"
