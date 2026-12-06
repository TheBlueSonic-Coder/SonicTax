@echo off
rem Copyright (C) 2026 TheBlueSonic-Coder
rem SPDX-License-Identifier: GPL-3.0-only
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || goto folder_error
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
set "check=import sys, struct, sysconfig; sys.exit(not (sys.implementation.name == 'cpython' and sys.version_info[:2] == (3,14) and struct.calcsize('P') == 8 and sysconfig.get_platform() == 'win-amd64' and not sysconfig.get_config_var('Py_GIL_DISABLED')))"

if exist ".venv\Scripts\python.exe" goto verify

py.exe -3.14 -I -c "%check%" >nul 2>&1
if not errorlevel 1 (
    py.exe -3.14 -I -m venv ".venv"
    goto verify
)
if exist "%LOCALAPPDATA%\Python\bin\python.exe" (
    "%LOCALAPPDATA%\Python\bin\python.exe" -I -c "%check%" >nul 2>&1
    if not errorlevel 1 (
        "%LOCALAPPDATA%\Python\bin\python.exe" -I -m venv ".venv"
        goto verify
    )
)
for /f "delims=" %%P in ('where.exe $PATH:python.exe 2^>nul') do (
    if /i not "%%P"=="%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe" (
        "%%P" -I -c "%check%" >nul 2>&1
        if not errorlevel 1 (
            "%%P" -I -m venv ".venv"
            goto verify
        )
    )
)
echo SonicTax needs the standard 64-bit version of Python 3.14 for Windows.
echo Visit https://www.python.org/downloads/windows/ and choose Python 3.14 x64.
echo If using the standalone Python installer, select Add Python to PATH.
echo Close this window after installing Python, then double-click Install SonicTax.cmd again.
goto failed

:verify
".venv\Scripts\python.exe" -I -c "%check%" >nul 2>&1
if errorlevel 1 (
    echo The SonicTax virtual environment could not be created or is incompatible.
    echo Rename the .venv folder if present, then run Install SonicTax.cmd again.
    goto failed
)
echo Installing and verifying SonicTax dependencies. An Internet connection is needed.
".venv\Scripts\python.exe" -I -m pip --isolated --disable-pip-version-check install --require-hashes --only-binary=:all: --force-reinstall -r "sonictax\requirements-sonictax-win-x64.txt"
if errorlevel 1 goto dependency_error
".venv\Scripts\python.exe" -I -m pip --isolated --disable-pip-version-check check
if errorlevel 1 goto dependency_error
echo.
echo SonicTax is ready. Double-click Start Demo.cmd to try the fictional example,
echo or Start SonicTax.cmd to open your investor store.
set "result=0"
goto finish

:dependency_error
echo Dependency installation or verification failed. Check the message above,
echo your Internet connection and available disk space, then run this script again.
:failed
set "result=1"
:finish
popd
pause
exit /b %result%

:folder_error
echo SonicTax could not open its program folder. Extract the whole ZIP first.
pause
exit /b 1
