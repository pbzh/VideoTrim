# Build the VideoTrim Windows installer end-to-end:
#   1. PyInstaller onedir build (build-windows.ps1)
#   2. Inno Setup compile (installer.iss)
#
# Requires:
#   pip install PyQt6 pyinstaller
#   ffmpeg / ffprobe on PATH (winget install ffmpeg)
#   Inno Setup 6  (winget install JRSoftware.InnoSetup)
#
# Produces: build\installer\VideoTrim-Setup-<version>.exe

#Requires -Version 5.1
param([string]$Version = '1.0.0')

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

Set-Location -LiteralPath $PSScriptRoot

# 1. Build the app folder. Icons are committed; run assets\make_icon.py to change them.
Write-Host "== Building app (PyInstaller) ==" -ForegroundColor Cyan
& "$PSScriptRoot\build-windows.ps1"

# 2. Locate the Inno Setup compiler (iscc.exe).
$isccCmd = Get-Command iscc.exe -ErrorAction SilentlyContinue
if ($isccCmd) {
    $iscc = $isccCmd.Source
} else {
    $candidates = @(
        "${env:ProgramFiles(x86)}\Inno Setup *\ISCC.exe",
        "${env:ProgramFiles}\Inno Setup *\ISCC.exe",
        "${env:LOCALAPPDATA}\Programs\Inno Setup *\ISCC.exe"
    )
    $iscc = Get-Item $candidates -ErrorAction SilentlyContinue |
        Select-Object -First 1 -ExpandProperty FullName
}
if (-not $iscc) {
    Write-Error "Inno Setup compiler (ISCC.exe) not found.`nInstall with: winget install JRSoftware.InnoSetup"
    exit 1
}

Write-Host "== Compiling installer (Inno Setup) ==" -ForegroundColor Cyan
Write-Host "Using ISCC: $iscc"
& $iscc "/DAppVersion=$Version" "installer.iss"
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed (exit $LASTEXITCODE)" }

Write-Host ""
Write-Host "Installer written to: build\installer\" -ForegroundColor Green
Get-ChildItem "build\installer\*.exe" | Select-Object Name, Length
