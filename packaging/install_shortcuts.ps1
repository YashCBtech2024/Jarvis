# Puts Jarvis on the Windows desktop and in the Start menu, for the current user only. No administrator rights.
#
#   powershell -ExecutionPolicy Bypass -File packaging\install_shortcuts.ps1            create both
#   powershell -ExecutionPolicy Bypass -File packaging\install_shortcuts.ps1 -Remove    remove both
#
# It creates two shortcut files and nothing else. Run it again after moving the Jarvis folder.
param(
    [string]$Exe = (Join-Path (Split-Path $PSScriptRoot -Parent) 'JarvisDesktop.exe'),
    [string]$DesktopFolder = [Environment]::GetFolderPath('Desktop'),
    [string]$StartMenuFolder = [Environment]::GetFolderPath('Programs'),
    [switch]$Remove
)
$ErrorActionPreference = 'Stop'
$links = @((Join-Path $DesktopFolder 'Jarvis.lnk'), (Join-Path $StartMenuFolder 'Jarvis.lnk'))
$shell = New-Object -ComObject WScript.Shell
foreach ($link in $links) {
    if (Test-Path -LiteralPath $link) {
        $target = $shell.CreateShortcut($link).TargetPath
        if ((Split-Path $target -Leaf) -ne 'JarvisDesktop.exe') {
            Write-Output "left alone: $link (it opens $target)"
            continue
        }
    }
    if ($Remove) {
        if (Test-Path -LiteralPath $link) { Remove-Item -LiteralPath $link; Write-Output "removed: $link" }
        continue
    }
    if (-not (Test-Path -LiteralPath $Exe)) { throw "JarvisDesktop.exe was not found at $Exe" }
    $s = $shell.CreateShortcut($link)
    $s.TargetPath = (Resolve-Path -LiteralPath $Exe).Path
    $s.WorkingDirectory = Split-Path $s.TargetPath -Parent
    $s.IconLocation = "$($s.TargetPath),0"
    $s.Description = 'Jarvis, the local assistant'
    $s.Save()
    Write-Output "created: $link"
}
