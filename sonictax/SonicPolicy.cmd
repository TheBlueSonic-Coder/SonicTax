@echo off
setlocal
set "POLICY_PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%POLICY_PYTHON%" set "POLICY_PYTHON=%~dp0..\.venv\Scripts\python.exe"
if not exist "%POLICY_PYTHON%" set "POLICY_PYTHON=%~dp0..\..\.venv\Scripts\python.exe"
if not exist "%POLICY_PYTHON%" (
    echo SonicPolicy needs the SonicTax environment. Install SonicTax first.
    if "%~1"=="" pause
    exit /b 1
)
if exist "%~dp0sonic_policy_ui\__main__.py" (
    if "%~1"=="" goto maintainer
    if "%~1"=="--workspace" goto maintainer
    if "%~1"=="--port" goto maintainer
    if "%~1"=="--no-browser" goto maintainer
)
if "%~1"=="" (
    "%POLICY_PYTHON%" -B "%~dp0sonic_policy.py" --help
    echo Open SONICPOLICY.md in this folder for the annual maintenance steps.
    pause
    exit /b 0
)
"%POLICY_PYTHON%" -B "%~dp0sonic_policy.py" %*
exit /b %errorlevel%

:maintainer
pushd "%~dp0" || exit /b 1
"%POLICY_PYTHON%" -B -m sonic_policy_ui %*
set "POLICY_EXIT=%errorlevel%"
popd
exit /b %POLICY_EXIT%
