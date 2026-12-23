<#
    Backs up everything that is yours and cannot be downloaded again.

    Model weights are deliberately OPTIONAL: they are several GB and can be
    re-fetched with JarvisSetup.exe. Your memory, preferences and
    conversation history cannot be re-fetched, so they are always included.

    Usage:
      .\Backup_Jarvis.ps1                      # everything except weights
      .\Backup_Jarvis.ps1 -IncludeModels       # everything, several GB
      .\Backup_Jarvis.ps1 -Destination D:\bk   # somewhere else
#>
param(
    [string]$Destination = "$env:USERPROFILE\Jarvis_Backups",
    [switch]$IncludeModels,
    [switch]$NoZip
)

$ErrorActionPreference = "Stop"
$root  = Split-Path -Parent $MyInvocation.MyCommand.Path
$stamp = Get-Date -Format "yyyy-MM-dd_HHmmss"
$stage = Join-Path $Destination "jarvis_backup_$stamp"

Write-Host "Backing up from $root" -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $stage | Out-Null

# What is irreplaceable, in priority order.
$items = @(
    @{ path = "data";             what = "memory, history, preferences, collected experience" },
    @{ path = ".jarvis";          what = "project settings and skills" },
    @{ path = "ml\checkpoints";   what = "training checkpoints" },
    @{ path = "ml\adapters";      what = "trained adapters" },
    @{ path = "ml\data";          what = "training datasets" },
    @{ path = "ml\reports";       what = "benchmark and training reports" },
    @{ path = "settings.example.json"; what = "settings template" }
)
if ($IncludeModels) {
    $items += @{ path = "ml\models"; what = "model weights (large)" }
}

$copied = 0
foreach ($item in $items) {
    $src = Join-Path $root $item.path
    if (-not (Test-Path $src)) {
        Write-Host ("  skip  {0,-22} not present" -f $item.path) -ForegroundColor DarkGray
        continue
    }
    $dst = Join-Path $stage $item.path
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dst) | Out-Null
    Copy-Item $src $dst -Recurse -Force
    $size = (Get-ChildItem $dst -Recurse -File -ErrorAction SilentlyContinue |
             Measure-Object Length -Sum).Sum
    Write-Host ("  ok    {0,-22} {1,8:N1} MB  {2}" -f $item.path, ($size/1MB), $item.what)
    $copied++
}

# A manifest, so a restore can tell what it is looking at.
@{
    created      = (Get-Date).ToString("o")
    source       = $root
    machine      = $env:COMPUTERNAME
    includesModels = [bool]$IncludeModels
    items        = ($items | ForEach-Object { $_.path })
} | ConvertTo-Json | Set-Content (Join-Path $stage "manifest.json") -Encoding utf8

if (-not $NoZip) {
    $zip = "$stage.zip"
    Write-Host "Compressing..." -ForegroundColor Cyan
    Compress-Archive -Path "$stage\*" -DestinationPath $zip -Force
    Remove-Item $stage -Recurse -Force
    $mb = (Get-Item $zip).Length / 1MB
    Write-Host ("`nBackup complete: {0}  ({1:N1} MB)" -f $zip, $mb) -ForegroundColor Green
} else {
    Write-Host "`nBackup complete: $stage" -ForegroundColor Green
}

if (-not $IncludeModels) {
    Write-Host "`nModel weights were NOT included (several GB)." -ForegroundColor Yellow
    Write-Host "Re-download them on the new machine with:  JarvisSetup.exe"
    Write-Host "Or re-run this with -IncludeModels for a fully self-contained backup."
}
