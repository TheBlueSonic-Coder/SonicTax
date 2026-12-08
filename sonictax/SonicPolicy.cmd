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
if "%~1"=="" (
    "%POLICY_PYTHON%" -B "%~dp0sonic_policy.py" --help
    echo Open SONICPOLICY.md in this folder for the annual maintenance steps.
    pause
    exit /b 0
)
"%POLICY_PYTHON%" -B "%~dp0sonic_policy.py" %*
exit /b %errorlevel%
