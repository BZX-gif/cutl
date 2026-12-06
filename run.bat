@echo off
rem CUTLY launcher (Windows): creates .venv on first run, installs the GUI
rem dependency if missing, then starts the app.
rem Pass CLI args through, e.g.  run.bat --cli doctor
setlocal
cd /d "%~dp0"

where py >nul 2>nul && set "PY=py -3" || set "PY=python"
%PY% --version >nul 2>nul || (echo Python 3.11+ not found. Install Python 3.11+ from https://www.python.org/downloads/ & exit /b 1)

if not exist .venv (
  echo Creating virtual environment (.venv)...
  %PY% -m venv .venv
)

.venv\Scripts\python -c "import PySide6" >nul 2>nul || (
  echo Installing GUI dependency (PySide6)...
  .venv\Scripts\pip install -r requirements.txt
)

.venv\Scripts\python -m cutly %*
endlocal
