@echo off
chcp 65001 >nul
title WeChat AI Assistant v4
cd /d "%~dp0"

rem ============================================================
rem  NOTE: This file is intentionally ASCII-only.
rem  cmd.exe mis-parses UTF-8 batch files: multi-byte characters
rem  desync the line parser and split lines into bogus commands
rem  (e.g. "'exist' is not recognized as an internal command").
rem  All Chinese messages are printed by main.py instead, which
rem  handles encoding properly.
rem ============================================================

echo ============================================================
echo   WeChat AI Assistant v4  -  starting
echo ============================================================
echo.

rem ---- Step 1: locate a usable Python -------------------------
rem  Never fall back to pythonw.exe: it has no console, so the
rem  window would flash and vanish with no logs at all.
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
  echo [ERROR] Python not found.
  echo.
  echo   Please install Python 3.10 or newer from python.org
  echo   and make sure "Add Python to PATH" is checked.
  echo.
  pause
  exit /b 1
)

rem verify it actually runs (some leftover paths are empty shells)
"%PY%" -c "import sys" >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Found %PY% but it does not run.
  echo         Please reinstall Python 3.10 or newer.
  echo.
  pause
  exit /b 1
)

rem  Do NOT try to capture the version with `for /f ... in ('"%PY%" -c "..."')`:
rem  the nested double quotes make cmd /c mangle the command
rem  ("'...python.exe" -c "import' is not recognized"). Print it directly instead.
echo [1/3] Using Python:
"%PY%" -c "import sys;print('        version', sys.version.split()[0]);print('        path   ', sys.executable)"
if errorlevel 1 echo        version (query failed, but the interpreter works)
echo.
rem ---- Step 2: check dependencies -----------------------------
rem  ★ 升级任务书 P0-2（2026-10-29）：启动脚本不再自动联网安装依赖。
rem    生产式使用要求启动行为可预期、可离线；装依赖是一次性动作，
rem    归 install.bat 负责。缺依赖时只提示、不联网。
set "DEPS=win32gui, win32ui, win32process, rapidocr, onnxruntime, cv2, numpy, PIL, pyautogui, pyperclip, requests"

echo [2/3] Checking dependencies...
"%PY%" -c "import %DEPS%" >nul 2>&1
if errorlevel 1 (
  echo.
  echo [ERROR] Missing Python packages. Do NOT install on startup anymore.
  echo.
  echo   Fix it once by running:   install.bat
  echo   or manually:
  echo     "%PY%" -m pip install -r requirements.txt
  echo.
  pause
  exit /b 1
) else (
  echo        All dependencies present.
)
echo.

rem ---- Step 3: launch ----------------------------------------
echo [3/3] Launching...
echo.
echo ------------------------------------------------------------
echo   Stop hotkey : Ctrl + Alt + Shift + Q
echo                 ^(config says Ctrl+Alt+Q, but that one is
echo                  taken on this PC, so the program auto-falls
echo                  back to the Shift variant. See the log below.^)
echo.
echo   Other ways to stop: the web panel button, or stop.bat
echo.
echo   You may minimize this window, but do NOT close it.
echo ------------------------------------------------------------
echo.

rem  %* is forwarded to main.py. The desktop shortcut path
rem  (panel.bat -> _open_panel.py) passes --no-browser, because that
rem  script opens the browser itself once the panel really answers --
rem  otherwise you would get two tabs, and the first one would be an
rem  error page because the server is not up yet.
"%PY%" "%~dp0main.py" %*
set "EXITCODE=%ERRORLEVEL%"

echo.
echo ------------------------------------------------------------
if "%EXITCODE%"=="0" (
  echo Program exited normally.
) else (
  echo Program exited with code %EXITCODE%.
  echo If there are errors above, screenshot them and send them over.
)
echo ------------------------------------------------------------
echo.
pause
exit /b %EXITCODE%
