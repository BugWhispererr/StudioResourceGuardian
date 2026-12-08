# Studio Resource Guardian - one Windows sample as compact JSON. Read-only. Run inline via -EncodedCommand.
$ErrorActionPreference = 'SilentlyContinue'
$o = [ordered]@{}
$c = Get-Counter '\Memory\Available MBytes', '\Memory\Committed Bytes', '\Memory\Commit Limit', '\Memory\Pages Input/sec', '\Processor(_Total)\% Processor Time'
foreach ($s in $c.CounterSamples) {
  switch -Wildcard ($s.Path) {
    '*available mbytes' { $o.win_avail_mb = [int]$s.CookedValue }
    '*committed bytes'  { $o.win_commit_mb = [int]($s.CookedValue / 1MB) }
    '*commit limit'     { $o.win_commit_limit_mb = [int]($s.CookedValue / 1MB) }
    '*pages input/sec'  { $o.win_pages_in_s = [int]$s.CookedValue }
    '*processor time'   { $o.win_cpu_pct = [math]::Round($s.CookedValue, 1) }
  }
}
$all = Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId, Name, CommandLine, CreationDate, WorkingSetSize, PrivatePageCount
$alive = @{}; foreach ($p in $all) { $alive[[int]$p.ProcessId] = $true }
$counts = @{}; $priv = @{}
foreach ($p in $all) {
  $n = $p.Name.ToLower(); $counts[$n] = 1 + [int]$counts[$n]; $priv[$n] = [long]$priv[$n] + [long]$p.PrivatePageCount
}
$o.counts = @{}; $o.priv_mb = @{}
foreach ($n in 'chrome.exe','brave.exe','msedge.exe','node.exe','python.exe','ffmpeg.exe','powershell.exe','vmmemwsl') {
  $o.counts[$n] = [int]$counts[$n]; $o.priv_mb[$n] = [int]([long]$priv[$n] / 1MB)
}
# Top-level automation browsers (no --type=) and their whole trees' memory.
$byParent = @{}; foreach ($p in $all) { $byParent[[int]$p.ParentProcessId] += ,$p }
$o.automation = @()
foreach ($p in $all) {
  $cl = [string]$p.CommandLine
  if ($p.Name -notmatch '^(chrome|msedge|chrome-headless-shell|brave)\.exe$') { continue }
  if ($cl -match '--type=') { continue }
  if ($cl -notmatch '--headless|--remote-debugging-port') { continue }
  $tree = 0L; $stack = New-Object System.Collections.Stack; $stack.Push([int]$p.ProcessId); $nproc = 0
  while ($stack.Count) { $id = $stack.Pop(); foreach ($k in $byParent[$id]) { $tree += [long]$k.PrivatePageCount; $nproc++; $stack.Push([int]$k.ProcessId) } }
  $udd = ''; if ($cl -match '--user-data-dir=("([^"]+)"|(\S+))') { $udd = if ($matches[2]) { $matches[2] } else { $matches[3] } }
  $port = 0; if ($cl -match '--remote-debugging-port=(\d+)') { $port = [int]$matches[1] }
  $o.automation += [ordered]@{ pid = [int]$p.ProcessId; ppid = [int]$p.ParentProcessId; parent_alive = [bool]$alive[[int]$p.ParentProcessId];
    name = $p.Name; created = $p.CreationDate.ToString('o'); age_h = [math]::Round(((Get-Date) - $p.CreationDate).TotalHours, 2);
    udd = $udd; port = $port; headless = ($cl -match '--headless'); tree_mb = [int](($tree + [long]$p.PrivatePageCount) / 1MB); children = $nproc;
    cmd = $cl.Substring(0, [Math]::Min(400, $cl.Length)) }
}
# Managed launchers (sgjob hosts: PowerShell whose encoded command starts with the SgJobLauncher marker) and Windows-side workers.
$o.sgjob = @(); $o.workers = @()
foreach ($p in $all) {
  $cl = [string]$p.CommandLine
  $isJob = $false
  if ($p.Name -eq 'powershell.exe' -and $cl -match '-EncodedCommand\s+(\S+)') {
    try { $isJob = ([Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($matches[1]))).StartsWith('# SgJobLauncher ') } catch {}
  }
  if ($isJob) { $o.sgjob += [ordered]@{ pid = [int]$p.ProcessId; ppid = [int]$p.ParentProcessId; age_h = [math]::Round(((Get-Date) - $p.CreationDate).TotalHours, 2) } }
  elseif ($p.Name -match '^(node|python|pythonw|ffmpeg)\.exe$' -and $cl -notmatch 'WindowsApps') {
    $o.workers += [ordered]@{ pid = [int]$p.ProcessId; ppid = [int]$p.ParentProcessId; name = $p.Name; ws_mb = [int]($p.WorkingSetSize / 1MB); cmd = $cl.Substring(0, [Math]::Min(240, $cl.Length)) }
  }
}
# TCP listeners/connections come from netstat.exe on the WSL side (Get-NetTCPConnection cost ~0.7 s CPU).
$o | ConvertTo-Json -Depth 5 -Compress
