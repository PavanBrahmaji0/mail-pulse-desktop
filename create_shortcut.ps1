<#
.SYNOPSIS
    Creates a Windows Desktop shortcut for MailPulse Desktop with a custom icon.
#>
$ErrorActionPreference = "Stop"

$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$IconPath = Join-Path $AppDir "assets\app_icon.ico"
$VbsLauncher = Join-Path $AppDir "launch_desktop.vbs"
$PythonExe = Join-Path $AppDir ".venv\Scripts\python.exe"
$IconScript = Join-Path $AppDir "icon_gen.py"

if (-not (Test-Path $IconPath)) {
    if (Test-Path $PythonExe) {
        & $PythonExe $IconScript | Out-Null
    }
}

$DesktopPath = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $DesktopPath "MailPulse Desktop.lnk"

$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = "wscript.exe"
$Shortcut.Arguments = "`"$VbsLauncher`""
$Shortcut.WorkingDirectory = $AppDir
$Shortcut.Description = "MailPulse Desktop - Multi-Email & PDF Summarizer"
if (Test-Path $IconPath) {
    $Shortcut.IconLocation = "$IconPath, 0"
}
$Shortcut.Save()

Write-Output "Created Desktop shortcut at: $ShortcutPath"
