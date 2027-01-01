# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
# relay.ps1: what the client host's ssh runs, as   $input | & ([scriptblock]::Create([IO.File]::ReadAllText("...\relay.ps1")))
# sshd lands in PowerShell 5.1, and PowerShell's host owns the session's stdin: a native program it starts, or a raw read of the
# standard input stream, receives only the first chunk; the host's own $input pipeline streams every line. So each line of $input
# is written to the agent's named pipe here (the client sends pure-ASCII JSON lines), and the agent's bytes are copied unchanged
# to the raw standard output. No native program sits in the data path, nothing is installed, no execution policy is changed.
# If the agent is not running its logon task is started; if it still cannot be reached, every call is answered with the reason.
# If the agent restarts while this relay runs (reinstall, crash), the next line reconnects to the new agent and the relay first
# emits the notification aetherion/agent_restarted (params.keep = the id of the line that reconnected), so remote.py can fail the calls the old agent never answered (they are lost) and
# the MCP session goes on. The agent keeps no MCP handshake state, so nothing is replayed; window attachments are gone with it.
param([string]$RequestedPipe)
begin {
  $ErrorActionPreference = 'Stop'
  $wcuHome = Join-Path $env:LOCALAPPDATA 'AetherionWinCU'
  $pipeName = 'aetherion-wincu-' + $env:USERNAME.ToLower()
  if ($PSBoundParameters.ContainsKey('RequestedPipe')) {
    if ($RequestedPipe -notmatch '\A[a-zA-Z0-9_-]{1,100}\z' -or $RequestedPipe -eq $pipeName) { throw 'Invalid dev pipe name' }
    $pipeName = $RequestedPipe
    $wcuHome = Join-Path $env:LOCALAPPDATA 'AetherionWinCU-dev'
  }
  $utf8 = New-Object Text.UTF8Encoding($false)
  $out = [Console]::OpenStandardOutput()
  $script:tools = $null
  function Connect-Agent([int]$ms) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($sw.ElapsedMilliseconds -lt $ms) {
      $p = New-Object IO.Pipes.NamedPipeClientStream('.', $pipeName, [IO.Pipes.PipeDirection]::InOut, [IO.Pipes.PipeOptions]::Asynchronous)
      try { $p.Connect(500); return $p } catch { $p.Dispose(); Start-Sleep -Milliseconds 200 }
    }
    return $null
  }
  function Open-Agent {
    $script:why = $null
    $script:pipe = Connect-Agent 1500
    if (-not $script:pipe -and $RequestedPipe) {
      $script:why = "dev pipe $pipeName is not running; start dev_run.ps1 in AetherionWinCU-dev"
    } elseif (-not $script:pipe) {
      try { Start-ScheduledTask -TaskName 'AetherionWinCU-Agent'; $script:pipe = Connect-Agent 15000 }
      catch { $script:why = "the logon task AetherionWinCU-Agent could not start ($($_.Exception.Message)); is the agent installed?" }
      if (-not $script:pipe -and -not $script:why) { $script:why = 'the agent did not answer within 15 s after its task started' }
    }
    if ($script:pipe) { $script:down = $script:pipe.CopyToAsync($out, 65536) }
    else {
      $script:down = $null
      $script:text = "The Windows computer-use agent is not running in $env:USERNAME's desktop session on $env:COMPUTERNAME`: $($script:why). It runs only while that user is logged in on the machine's own screen. Log in there, or rerun windows/install.sh from the client host. Nothing was captured and no input was sent."
      if (-not $script:tools) { $script:tools = [IO.File]::ReadAllText((Join-Path $wcuHome 'tools.json')) }
    }
  }
  function Send-Line([string]$s) { $b = $utf8.GetBytes($s + "`n"); $out.Write($b, 0, $b.Length); $out.Flush() }
  # $line is the client line that found the old agent gone: it goes to the new agent, so its id is not among the lost calls.
  function Reopen-Agent([string]$line) {
    try { $script:pipe.Dispose() } catch { }
    Open-Agent
    $keep = 'null'
    try { $m = $line | ConvertFrom-Json; if ($null -ne $m.id) { $keep = $m.id | ConvertTo-Json -Compress } } catch { }
    if ($script:pipe) { Send-Line ('{"jsonrpc":"2.0","method":"aetherion/agent_restarted","params":{"keep":' + $keep + '}}') }
  }
  Open-Agent
}
process {
  $line = [string]$_
  if ($line.Trim().Length -eq 0) { return }
  if ($script:pipe -and $script:down.IsCompleted) { Reopen-Agent $line }   # the agent went away: reach the new one
  if ($script:pipe) {
    $bytes = $utf8.GetBytes($line + "`n")
    try { $script:pipe.Write($bytes, 0, $bytes.Length); $script:pipe.Flush(); return }
    catch { Reopen-Agent $line }
    if ($script:pipe) {
      try { $script:pipe.Write($bytes, 0, $bytes.Length); $script:pipe.Flush(); return } catch { try { $script:pipe.Dispose() } catch { }; Open-Agent }
      if ($script:pipe) { $script:pipe.Write($bytes, 0, $bytes.Length); $script:pipe.Flush(); return }
    }
  }
  try { $msg = $line | ConvertFrom-Json } catch { return }
  if ($null -eq $msg.id) { return }
  $id = $msg.id | ConvertTo-Json -Compress
  switch ($msg.method) {
    'initialize' { $result = '{"protocolVersion":"2024-11-05","capabilities":{"tools":{}},"serverInfo":{"name":"windows-computer-use","version":"relay-only"}}' }
    'tools/list' { $result = '{"tools":' + $script:tools + '}' }
    'tools/call' { $result = '{"content":[{"type":"text","text":' + ($script:text | ConvertTo-Json -Compress) + '}],"isError":true}' }
    default { $result = '{}' }
  }
  Send-Line ('{"jsonrpc":"2.0","id":' + $id + ',"result":' + $result + '}')
}
end {
  if ($script:pipe) { $script:pipe.Dispose() }
}
