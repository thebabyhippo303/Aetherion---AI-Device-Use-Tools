# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
# Run from the scratch folder after copying agent/*.cs, tools.json, relay.ps1 and both scratch scripts there.
param([switch]$Stop)
$ErrorActionPreference = 'Stop'
if ($env:COMPUTERNAME -ne 'Hippo_Command') { throw 'This dev task and config are for the gaming desktop only' }
$homeDir = Join-Path $env:LOCALAPPDATA 'AetherionWinCU-dev'
if ($PSScriptRoot -ne $homeDir) { throw "Run this script only from $homeDir" }
$name = 'AetherionWinCU-Dev'
$exe = Join-Path $homeDir 'AetherionWinCU-agent.exe'
$pipe = 'aetherion-wincu-dev-' + $env:USERNAME.ToLowerInvariant()
$arguments = "agent --pipe $pipe"
$task = Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue
if ($task -and ($task.Actions.Count -ne 1 -or $task.Actions[0].Execute -ne $exe -or $task.Actions[0].Arguments -ne $arguments)) {
  throw "Existing $name task does not match this scratch agent"
}
if ($Stop) {
  if ($task) {
    Stop-ScheduledTask -InputObject $task
    Unregister-ScheduledTask -TaskName $name -TaskPath '\' -Confirm:$false
  }
  Get-Process -Name 'AetherionWinCU-agent' -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe } | ForEach-Object {
    $_.Kill()
    if (-not $_.WaitForExit(5000)) { throw 'Scratch process did not stop' }
  }
  "Stopped $name"
  return
}
if ($task) { throw "$name already exists; use -Stop before rebuilding" }
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $homeDir 'scratch-selftest.ps1') -BuildAgent
if ($LASTEXITCODE) { throw "Scratch compile/selftest failed ($LASTEXITCODE)" }
@{ machine = 'desktop-dev'; headed_block = @() } | ConvertTo-Json -Compress | Set-Content -Encoding ASCII (Join-Path $homeDir 'config.json')
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $exe -Argument $arguments -WorkingDirectory $homeDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable
$settings.Priority = 6
Register-ScheduledTask -TaskName $name -TaskPath '\' -Action $action -Trigger $trigger -Principal $principal -Settings $settings | Out-Null
Start-ScheduledTask -TaskName $name -TaskPath '\'
"Started $name ($exe $arguments)"
