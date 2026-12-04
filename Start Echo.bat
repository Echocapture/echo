@echo off
setlocal
set "VENV=%LOCALAPPDATA%\Echo\venv"
if not exist "%VENV%\Scripts\pythonw.exe" (
  echo First run: setting up Echo, this takes a minute...
  py -3 -m venv "%VENV%" || (echo Python 3 is required: https://www.python.org/downloads/ & pause & exit /b 1)
  "%VENV%\Scripts\python.exe" -m pip install --quiet --upgrade pip
  "%VENV%\Scripts\python.exe" -m pip install --quiet -r "%~dp0requirements.txt" || (pause & exit /b 1)
)
where ffmpeg >nul 2>nul || (
  if not exist "%LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg*" (
    echo ffmpeg is required. Install it with:  winget install Gyan.FFmpeg
    pause
    exit /b 1
  )
)
start "" "%VENV%\Scripts\pythonw.exe" "%~dp0echo.py"
