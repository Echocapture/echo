# Builds Echo-Setup.exe from this folder in one go.
#
# Needs: Python 3.12 (with: python -m pip install -r requirements-build.txt),
#        Inno Setup 6 (https://jrsoftware.org/isinfo.php) and ffmpeg (winget install Gyan.FFmpeg).
#
# Run from PowerShell in this folder:   .\build.ps1
# The installer ends up in build\Echo-Setup.exe

param(
    [string]$Python = "python",
    [string]$Iscc = "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
)
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$build = Join-Path $root "build"
# PyInstaller's working files go in a short temp folder: deep project paths can pass
# Windows' 260-character path limit.
$work = Join-Path $env:TEMP "echo-build"

if (-not (Test-Path $Iscc)) { $Iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" }
if (-not (Test-Path $Iscc)) { throw "Inno Setup 6 not found. Install it, or pass -Iscc <path to ISCC.exe>." }
$ffmpeg = (Get-Command ffmpeg -ErrorAction SilentlyContinue).Source
if (-not $ffmpeg) { throw "ffmpeg not found. Install it with: winget install Gyan.FFmpeg" }

$version = (Select-String -Path (Join-Path $root "echo.py") -Pattern '^APP_VERSION = "([^"]+)"').Matches[0].Groups[1].Value
Write-Host "Building Echo $version"

# 1. Echo.exe and its files
& $Python -m PyInstaller --noconfirm --windowed --name Echo `
    --icon (Join-Path $root "installer\echo.ico") `
    --collect-data soundcard --hidden-import pystray._win32 --hidden-import echo_audio --hidden-import echo_report `
    --exclude-module matplotlib --exclude-module scipy `
    --distpath (Join-Path $work "dist") --workpath (Join-Path $work "work") --specpath $work `
    (Join-Path $root "echo.py")
if ($LASTEXITCODE) { throw "PyInstaller failed" }

# 2. ffmpeg goes next to Echo.exe
Copy-Item $ffmpeg (Join-Path $work "dist\Echo\ffmpeg.exe") -Force

# 3. The installer
New-Item -ItemType Directory -Force $build | Out-Null
Push-Location (Join-Path $root "installer")
try {
    & $Iscc /Q "/DSrcDir=$work\dist\Echo" "/DOutDir=$build" Echo.iss
    if ($LASTEXITCODE) { throw "Inno Setup failed" }
} finally { Pop-Location }

Write-Host "Done: $build\Echo-Setup.exe"
