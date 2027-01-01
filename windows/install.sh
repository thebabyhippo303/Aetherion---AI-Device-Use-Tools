#!/bin/bash
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
# install.sh USER@HOST MACHINE [HEADED_BLOCK]     install / update the Aetherion Windows computer-use agent on a Windows machine
#   install.sh user@windows-host desktop
#   install.sh user@shared-pc workstation "09:00-17:00"
# Copies agent/ to %LOCALAPPDATA%\AetherionWinCU\src on that machine and runs build.ps1 there: compiled with the C# compiler of
# Windows' own .NET Framework 4, config written, logon task AetherionWinCU-Agent (interactive session, not elevated) registered and
# started, selftest run. Installs nothing else and touches no other folder. Then register the machine as its own MCP server:
#   remote.py USER@HOST [--guard NAME]     (see README.md)
set -euo pipefail
HOST=${1:?USER@HOST}; MACHINE=${2:?machine name, e.g. desktop or workstation}; BLOCK=${3:-}
HERE=$(cd "$(dirname "$0")" && pwd -P)
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR "$HOST")
DEST=$("${SSH[@]}" 'Write-Output (Join-Path $env:LOCALAPPDATA "AetherionWinCU\src")' </dev/null | tr -d '\r')
"${SSH[@]}" "New-Item -ItemType Directory -Force '$DEST' | Out-Null; Remove-Item '$DEST\\*.cs' -ErrorAction SilentlyContinue" </dev/null
scp -q -o BatchMode=yes -o LogLevel=ERROR "$HERE"/agent/*.cs "$HERE"/agent/tools.json "$HERE"/agent/build.ps1 "$HERE"/agent/relay.ps1 "$HOST:${DEST//\\//}/"
EXTRA=""; [ -n "$BLOCK" ] && EXTRA=" -HeadedBlock '$BLOCK'"
"${SSH[@]}" "powershell -NoProfile -ExecutionPolicy Bypass -File '$DEST\\build.ps1' -Machine '$MACHINE'$EXTRA; exit \$LASTEXITCODE" </dev/null
