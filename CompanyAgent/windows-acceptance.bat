@echo off
setlocal
chcp 65001 >nul
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%~dp0..\runtime\python.exe"
if not exist "%PY%" (
  echo CompanyAgent runtime missing. Please run start.bat first.
  if "%~1"=="" pause
  exit /b 2
)
echo CompanyAgent Windows acceptance. Only synthetic files and a temporary test window are used.
echo Please stay logged in and keep the desktop unlocked until the test window closes.
"%PY%" -I -B -X utf8 "%~dp0agent\native\acceptance.py" %*
set "RESULT=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %RESULT%
