@echo off
chcp 65001 >nul
title Stop WeChat AI Assistant
cd /d "%~dp0"

rem ============================================================
rem  This file MUST stay pure ASCII.
rem
rem  cmd.exe computes the byte offset of the next line it will
rem  read. When the batch file contains multi-byte characters and
rem  the codepage does not match the file encoding, that offset
rem  drifts and cmd starts executing fragments of later lines as
rem  commands -- you get a screenful of
rem  "'xxx' is not recognized as an internal or external command".
rem  So: no Chinese here. main.py prints the Chinese messages.
rem
rem  Also do NOT use bare "timeout": if Git Bash / MSYS is in PATH
rem  it resolves to the Unix timeout and fails with
rem  "timeout: invalid time interval '/t'". Always use the full path.
rem ============================================================

if not exist "data" mkdir "data"
echo stop > "data\stop_request"

rem  Tell the watchdog this is an INTENTIONAL stop, so it does NOT
rem  restart the program behind the user's back (2026-09-29).
rem  main.py writes the same marker when it exits on its own; this
rem  line covers the case where main.py is already gone/hung.
echo user-stop > "data\clean_exit"

echo.
echo   Stop request sent.
echo   The program will exit cleanly within a second
echo   ^(hotkey unregistered, single-instance lock released^).
echo.
echo   If nothing happens, just close the black window by hand.
echo.

"%SystemRoot%\System32\timeout.exe" /t 3 >nul 2>&1
if errorlevel 1 "%SystemRoot%\System32\ping.exe" -n 4 127.0.0.1 >nul 2>&1
exit /b 0
