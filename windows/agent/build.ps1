# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
# build.ps1 (runs ON the Windows machine, from install.sh): compile the Aetherion Windows computer-use agent with the C# compiler
# that ships with Windows' .NET Framework 4, write its config, register the logon task in the user's interactive session, start it.
# Installs only into %LOCALAPPDATA%\AetherionWinCU (and the task AetherionWinCU-Agent); nothing system-wide, no packages, no admin rights used at run time.
param([Parameter(Mandatory = $true)][string]$Machine, [string]$HeadedBlock = "", [switch]$NoStart)
$ErrorActionPreference = "Stop"
$H = Join-Path $env:LOCALAPPDATA "AetherionWinCU"
$S = Join-Path $H "src"
$O = Join-Path $S "out"
$f = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319"
$w = "C:\Windows\System32\WinMetadata"
New-Item -ItemType Directory -Force $O | Out-Null
$refs = @("/r:$w\Windows.Foundation.winmd", "/r:$w\Windows.Media.winmd", "/r:$w\Windows.Graphics.winmd", "/r:$w\Windows.Storage.winmd",
  "/r:$w\Windows.Globalization.winmd", "/r:$f\System.Runtime.dll", "/r:$f\System.Runtime.WindowsRuntime.dll",
  "/r:$f\System.Runtime.InteropServices.WindowsRuntime.dll", "/r:System.Web.Extensions.dll", "/r:System.Drawing.dll", "/r:System.Core.dll",
  "/r:$f\WPF\UIAutomationClient.dll", "/r:$f\WPF\UIAutomationTypes.dll", "/r:$f\WPF\WindowsBase.dll")
$src = Get-ChildItem "$S\*.cs" | ForEach-Object { $_.FullName }
foreach ($t in @(@("exe", "AetherionWinCU.exe"), @("winexe", "AetherionWinCU-agent.exe"))) {
  $out = & "$f\csc.exe" /nologo /optimize+ /platform:x64 /target:$($t[0]) "/out:$O\$($t[1])" $refs $src 2>&1
  if ($LASTEXITCODE -ne 0) { $out | Write-Output; throw "csc failed for $($t[1])" }
}
# Config: machine name and optional quiet-hours blocks.
$blocks = @(); if ($HeadedBlock) { $blocks = @($HeadedBlock -split "," | ForEach-Object { $_.Trim() } | Where-Object { $_ }) }
$cfg = @{ machine = $Machine; headed_block = $blocks } | ConvertTo-Json -Compress
# Stop the running agent and relays, then swap the files in.
Get-Process -Name "AetherionWinCU-agent", "AetherionWinCU" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500
Copy-Item "$O\AetherionWinCU.exe", "$O\AetherionWinCU-agent.exe" $H -Force
Copy-Item "$S\tools.json", "$S\relay.ps1" $H -Force
Set-Content -Path (Join-Path $H "config.json") -Value $cfg -Encoding ASCII
# Created from an elevated ssh session: reset the ACLs to plain inheritance so the (non-elevated) user owns and can write everything.
& icacls.exe $H /reset /T /Q | Out-Null
# The logon task: runs the agent in this user's interactive session (Interactive logon type = only while logged on, no password stored),
# not elevated, no time limit, one instance.
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute (Join-Path $H "AetherionWinCU-agent.exe") -Argument "agent" -WorkingDirectory $H
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable
$settings.Priority = 6
Register-ScheduledTask -TaskName "AetherionWinCU-Agent" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
& (Join-Path $H "AetherionWinCU.exe") selftest
if ($LASTEXITCODE -ne 0) { throw "selftest failed" }
if (-not $NoStart) {
  Start-ScheduledTask -TaskName "AetherionWinCU-Agent"
  $pipe = "aetherion-wincu-" + $env:USERNAME.ToLower()
  for ($i = 0; $i -lt 40; $i++) { if ([System.IO.Directory]::GetFiles("\\.\pipe\") -contains "\\.\pipe\$pipe") { break }; Start-Sleep -Milliseconds 250 }
  $p = Get-Process -Name "AetherionWinCU-agent" -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($p) { "agent running: pid $($p.Id) session $($p.SessionId)" } else { throw "the agent did not start (is $env:USERNAME logged in on the console?)" }
}
"installed $(& (Join-Path $H 'AetherionWinCU.exe') version) for $Machine in $H; config $cfg"
