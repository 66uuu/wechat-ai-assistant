@echo off
chcp 65001 >nul
title WeChat AI Assistant - install dependencies
cd /d "%~dp0"

rem ============================================================
rem  install.bat -- one-time dependency installer (2026-10-29)
rem  Upgraded per P0-2: startup scripts must NOT auto-install.
rem  This file is intentionally ASCII-only (cmd.exe UTF-8 issue).
rem  Run this ONCE after cloning / upgrading / new machine.
rem ============================================================

echo ============================================================
echo   WeChat AI Assistant  -  dependency installer
echo ============================================================
echo.

rem ---- locate python (same order as start.bat) ----------------
set "PY="
for %%P in (
  "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
  "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
  "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
  "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
  "%USERPROFILE%\.workbuddy-ai\binaries\python\versions\3.13.12\python.exe"
  "%ProgramFiles%\Python312\python.exe"
  "%ProgramFiles%\Python313\python.exe"
  "C:\Python312\python.exe"
) do (
  if not defined PY if exist %%P set "PY=%%~P"
)
if not defined PY (
  for /f "delims=" %%L in ('where python 2^>nul') do (
    if not defined PY set "PY=%%L"
  )
)
if not defined PY (
  echo [ERROR] Python not found. Install Python 3.10+ first.
  pause
  exit /b 1
)

echo Using: %PY%
echo.

rem ---- install from requirements.txt (pinned, reproducible) ---
echo [1/2] Installing packages from requirements.txt ...
"%PY%" -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo [ERROR] pip install failed. Check your network or proxy, then rerun.
  pause
  exit /b 1
)

echo.
echo [2/2] Verifying imports ...
"%PY%" -c "import win32gui, win32ui, win32process, rapidocr, onnxruntime, cv2, numpy, PIL, pyautogui, pyperclip, requests"
if errorlevel 1 (
  echo [ERROR] Verification failed even after install. Screenshot this window.
  pause
  exit /b 1
)

echo.
echo ============================================================
echo   All dependencies installed and verified.
echo   Next steps:
echo     1. copy config.example.json -^> config.json (edit it)
echo     2. copy wechat_whitelist.example.txt -^> wechat_whitelist.txt
echo     3. run start.bat   (dry_run=true by default: no real sending)
echo ============================================================
pause
exit /b 0
