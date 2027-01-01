# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
# Compile and run in an isolated directory; no desktop, service, task or installed agent.
param([switch]$BuildAgent)
$ErrorActionPreference = 'Stop'
$s = Join-Path $env:LOCALAPPDATA 'AetherionWinCU-dev'
Set-Location $s
$env:TEMP = $env:TMP = $s
$f = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319'
$w = 'C:\Windows\System32\WinMetadata'
$refs = @("/r:$w\Windows.Foundation.winmd", "/r:$w\Windows.Media.winmd", "/r:$w\Windows.Graphics.winmd", "/r:$w\Windows.Storage.winmd",
  "/r:$w\Windows.Globalization.winmd", "/r:$f\System.Runtime.dll", "/r:$f\System.Runtime.WindowsRuntime.dll",
  "/r:$f\System.Runtime.InteropServices.WindowsRuntime.dll", "/r:System.Web.Extensions.dll", "/r:System.Drawing.dll", "/r:System.Core.dll",
  "/r:$f\WPF\UIAutomationClient.dll", "/r:$f\WPF\UIAutomationTypes.dll", "/r:$f\WPF\WindowsBase.dll")
& "$f\csc.exe" /nologo /optimize+ /platform:x64 /target:exe /out:AetherionWinCU.exe $refs (Get-ChildItem *.cs).FullName
if ($LASTEXITCODE) { exit $LASTEXITCODE }
if ($BuildAgent) {
  & "$f\csc.exe" /nologo /optimize+ /platform:x64 /target:winexe /out:AetherionWinCU-agent.exe $refs (Get-ChildItem *.cs).FullName
  if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
& .\AetherionWinCU.exe selftest
exit $LASTEXITCODE
