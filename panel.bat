@echo off
chcp 65001 >nul
title WeChat AI Assistant - Control Panel
cd /d "%~dp0"

rem ============================================================
rem  This file MUST stay pure ASCII + CRLF, and MUST NOT put raw
rem  parentheses in an echo line that sits inside an if-block.
rem
rem  Three cmd.exe traps are baked into this one screen of batch.
rem  Each produces a single misleading line of output, so they are
rem  written down here instead of being rediscovered later.
rem
rem  1) Encoding and line endings.
rem     cmd.exe computes the byte offset of the next line it will
rem     read. Multi-byte characters with a mismatched codepage make
rem     that offset drift, and LF-only line endings do the same.
rem     cmd then starts executing fragments of later lines, which
rem     looks like a screenful of
rem     "'xxx' is not recognized as an internal or external command".
rem     So: no Chinese in this file; the Python side prints Chinese.
rem
rem  2) Parentheses inside a block.
rem     Inside an if-block, a raw closing parenthesis in a plain
rem     echo line closes the block early. Everything after it is
rem     then run as a command, so a stray dot becomes the first
rem     token and cmd prints:
rem         . was unexpected at this time.
rem     Note this happens even when the branch is NOT taken, because
rem     cmd parses the whole block before testing the condition.
rem     So the batch exits with code 255 for no visible reason.
rem     Keep echo text free of parentheses. If one is truly needed,
rem     escape it with a caret.
rem
rem  3) "timeout" resolves to the Unix one under Git Bash or MSYS.
rem     Always call it by its full path.
rem
rem  Check 1 and 2 automatically:  python _fix_bat.py
rem  Run the whole entry-point chain:  python _test_panel_flow.py
rem ============================================================

set "PY="
for %%P in (
  "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
  "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
  "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
  "%USERPROFILE%\.workbuddy-ai\binaries\python\versions\3.13.12\python.exe"
  "%ProgramFiles%\Python312\python.exe"
) do (
  if not defined PY if exist %%P set "PY=%%~P"
)

if not defined PY (
  echo [ERROR] Python not found.
  echo         Run start.bat once, or install Python 3.10+ from python.org
  pause
  exit /b 1
)

"%PY%" "%~dp0_open_panel.py" %*
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" (
  echo.
  echo ------------------------------------------------------------
  echo   Could not open the control panel. Exit code = %RC%
  echo   Try double-clicking start.bat in this folder instead.
  echo ------------------------------------------------------------
  pause
)

exit /b %RC%
