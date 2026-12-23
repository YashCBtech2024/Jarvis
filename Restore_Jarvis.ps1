<#
    Restores a backup onto a fresh Windows machine.

    Run this from inside the Jarvis folder on the NEW machine, pointing at a
    backup zip or folder made by Backup_Jarvis.ps1.

    Existing files are moved aside rather than deleted, so a mistaken restore
    is recoverable. Nothing here is destructive without -Force.

    Usage:
      .\Restore_Jarvis.ps1 -Backup D:\jarvis_backup_2026-12-12_210000.zip
      .\Restore_Jarvis.ps1 -Backup D:\backups\jarvis_backup_... -Force
#>
param(
    [Parameter(Mandatory=$true)][string]$Backup,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not (Test-Path $Backup)) { throw "No backup at $Backup" }

# Unpack a zip to a temporary staging folder we clean up afterwards.
$temp = $null
if ($Backup -like "*.zip") {
    $temp = Join-Path ([System.IO.Path]::GetTempPath()) ("jarvis_restore_" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $temp | Out-Null
    Expand-Archive -Path $Backup -DestinationPath $temp -Force
    $source = $temp
} else {
    $source = $Backup
}

$manifestPath = Join-Path $source "manifest.json"
if (Test-Path $manifestPath) {
    $m = Get-Content $manifestPath -Raw | ConvertFrom-Json
    Write-Host "Backup made $($m.created) on $($m.machine)" -ForegroundColor Cyan
    Write-Host "Includes model weights: $($m.includesModels)"
} else {
    Write-Host "No manifest found - restoring anyway." -ForegroundColor Yellow
}

if (-not $Force) {
    Write-Host "`nThis will restore into: $root" -ForegroundColor Yellow
    $answer = Read-Host "Continue? (y/N)"
    if ($answer -ne "y") { Write-Host "Cancelled."; if ($temp) { Remove-Item $temp -Recurse -Force }; return }
}

$aside = Join-Path $root ("replaced_" + (Get-Date -Format "yyyy-MM-dd_HHmmss"))
$restored = 0
foreach ($entry in (Get-ChildItem $source -Exclude "manifest.json")) {
    $dst = Join-Path $root $entry.Name
    if (Test-Path $dst) {
        # Keep what was there. Losing a memory database to a restore would be
        # exactly the kind of silent data loss this script exists to prevent.
        New-Item -ItemType Directory -Force -Path $aside | Out-Null
        Move-Item $dst (Join-Path $aside $entry.Name) -Force
        Write-Host ("  moved aside  {0}" -f $entry.Name) -ForegroundColor DarkGray
    }
    Copy-Item $entry.FullName $dst -Recurse -Force
    Write-Host ("  restored     {0}" -f $entry.Name) -ForegroundColor Green
    $restored++
}

if ($temp) { Remove-Item $temp -Recurse -Force }

Write-Host "`nRestored $restored item(s)." -ForegroundColor Green
if (Test-Path $aside) { Write-Host "Previous files kept in: $aside" -ForegroundColor Yellow }

$models = Join-Path $root "ml\models"
if (-not (Test-Path $models) -or -not (Get-ChildItem $models -Filter *.gguf -ErrorAction SilentlyContinue)) {
    Write-Host "`nNo model weights present. Jarvis cannot think without them." -ForegroundColor Yellow
    Write-Host "Fetch them with:  JarvisSetup.exe"
} else {
    Write-Host "`nModel weights present. Start Jarvis with Jarvis.exe" -ForegroundColor Green
}
