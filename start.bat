@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title MeshFox launcher

rem ---- 1. config.yaml (first run: open Notepad to edit)
if exist "config.yaml" goto cfg_ok
copy /y "config.example.yaml" "config.yaml" >nul
echo First run: set source_dirs and shared_dir in config.yaml, save, and close Notepad.
start /wait notepad "config.yaml"
:cfg_ok

rem ---- 2. Python 3.9+
set "PY="
py -3 -c "import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if defined PY goto have_py
python -c "import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>&1
if not errorlevel 1 set "PY=python"
if defined PY goto have_py

echo Python 3.9+ not found. Trying winget...
where winget >nul 2>&1
if errorlevel 1 goto no_py
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
py -3 -c "import sys" >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if defined PY goto have_py

:no_py
echo.
echo Install Python 3.9+ from https://www.python.org/downloads/
echo ^(use the python.org installer; check "Add python.exe to PATH"^)
echo then run this file again.
pause
exit /b 1

rem ---- 3. venv + PyYAML
:have_py
if exist ".venv\Scripts\python.exe" goto venv_ok
echo Creating virtual environment...
%PY% -m venv .venv
if errorlevel 1 goto fail
:venv_ok
if exist ".venv\.deps_ok" goto deps_ok
echo Installing PyYAML...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q pyyaml
if errorlevel 1 goto fail
echo ok> ".venv\.deps_ok"
:deps_ok

rem ---- 4. setup (extension + local DB) and run
".venv\Scripts\python.exe" meshfox.py setup
if errorlevel 1 goto fail

echo Starting sync in a minimized window. Close that window to stop.
start "MeshFox" /min ".venv\Scripts\python.exe" meshfox.py run
exit /b 0

:fail
echo.
echo Setup failed. See the messages above.
pause
exit /b 1
