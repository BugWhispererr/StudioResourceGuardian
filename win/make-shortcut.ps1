# Studio Resource Guardian: desktop shortcut that starts the guardian in WSL (no-op if running) and opens the dashboard.
# Run by `sguard install --shortcut` (inline, via -EncodedCommand). Writes only <Root>\open-guardian.cmd and the .lnk.
param([int]$Port = 8820, [string]$Distro, [string]$Launcher, [string]$Name = 'Studio Guardian', [string]$Root)
if (-not $Root) { $Root = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'StudioGuardian' }
New-Item -ItemType Directory -Force -Path $Root | Out-Null
$cmd = Join-Path $Root 'open-guardian.cmd'
$wsl = if ($Distro) { "wsl.exe -d `"$Distro`" -e `"$Launcher`" start" } else { "wsl.exe -e `"$Launcher`" start" }
@"
@echo off
$wsl
start "" http://127.0.0.1:$Port/
"@ | Set-Content -Encoding ASCII $cmd
$desk = [Environment]::GetFolderPath('Desktop')
$lnk = Join-Path $desk ($Name + '.lnk')
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$s.TargetPath = $cmd; $s.WorkingDirectory = $Root; $s.WindowStyle = 7
$s.IconLocation = "$env:SystemRoot\System32\imageres.dll,109"; $s.Description = 'Studio Resource Guardian dashboard'
$s.Save()
"shortcut: $lnk"
