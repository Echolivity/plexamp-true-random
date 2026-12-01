@echo off
rem Double-click to start Plexamp True Random and open it in your browser.
rem Works from any folder: it always runs from the folder this file is in.
setlocal
cd /d "%~dp0"
title Plexamp True Random

rem If the app is already running, just open it. Never stop a running copy:
rem it may be in the middle of creating a playlist.
netstat -ano | findstr ":8765" | findstr "LISTENING" >nul
if not errorlevel 1 (
  echo Plexamp True Random is already running. Opening it in your browser...
  explorer "http://127.0.0.1:8765/"
  echo To update or restart it, close its other window first, then run this again.
  timeout /t 8 >nul
  exit /b 0
)

rem Get the latest version, if Git is installed. Local changes are never overwritten.
where git >nul 2>&1
if not errorlevel 1 (
  echo Checking for updates...
  git pull --ff-only
)

rem Create the private Python environment on first run.
if not exist ".venv\Scripts\python.exe" (
  echo Setting up for the first time...
  py -3 -m venv .venv 2>nul || python -m venv .venv
  if not exist ".venv\Scripts\python.exe" goto :no_python
)

rem Install or update the app only when the code has changed since last time.
set "HEAD=none"
for /f %%h in ('git rev-parse HEAD 2^>nul') do set "HEAD=%%h"
set "INSTALLED="
if exist ".venv\.installed" set /p INSTALLED=<".venv\.installed"
if not "%HEAD%"=="%INSTALLED%" (
  echo Installing the latest version...
  ".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -e .
  if errorlevel 1 goto :install_failed
  >".venv\.installed" echo %HEAD%
)

rem Open the browser a few seconds after the app starts.
start "" /b cmd /c "ping -n 4 127.0.0.1 >nul & explorer http://127.0.0.1:8765/"
echo.
echo Plexamp True Random is running at http://127.0.0.1:8765/
echo Keep this window open while you use it. Close it to stop the app.
echo.
".venv\Scripts\python.exe" -m uvicorn plexamp_true_random.main:app --host 127.0.0.1 --port 8765
echo.
echo The app has stopped.
pause
exit /b 0

:no_python
echo.
echo Python 3.11 or newer was not found. Install it from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" during setup, then run this again.
pause
exit /b 1

:install_failed
echo.
echo Installing the app failed. The messages above say why.
pause
exit /b 1
