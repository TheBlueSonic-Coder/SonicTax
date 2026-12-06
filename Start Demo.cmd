@echo off
rem Copyright (C) 2026 TheBlueSonic-Coder
rem SPDX-License-Identifier: GPL-3.0-only
setlocal EnableExtensions DisableDelayedExpansion
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Run Install SonicTax.cmd in this folder before starting the demo.
    pause
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" -E -s -B "%~dp0sonictax\start_windows.py" demo
set "result=%errorlevel%"
if not "%result%"=="0" (
    echo The SonicTax demo stopped with an error. See the message above.
    pause
)
exit /b %result%
