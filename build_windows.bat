@echo off
rem Build CUTLY.exe with PyInstaller (run on Windows).
rem NOTE: this script was authored on Linux and has NOT been executed on
rem Windows yet — see README "Packaging" for the equivalent manual command
rem and the FFmpeg bundling step. Report any issue you hit.
setlocal
cd /d "%~dp0"

where py >nul 2>nul && set "PY=py -3" || set "PY=python"

echo Installing build tools and GUI dependency...
%PY% -m pip install --upgrade pyinstaller PySide6 || exit /b 1

echo Building CUTLY.exe (this can take a few minutes)...
%PY% -m PyInstaller --noconfirm --clean --windowed --name CUTLY ^
  --collect-submodules cutly ^
  --hidden-import PySide6.QtMultimedia ^
  --hidden-import PySide6.QtMultimediaWidgets ^
  cutly_launcher.py || exit /b 1

echo.
echo Built: dist\CUTLY\CUTLY.exe
echo.
echo FFmpeg is NOT bundled by default (keeps the download small and licensing clean).
echo To bundle it: download a Windows FFmpeg build from https://ffmpeg.org/download.html
echo and copy ffmpeg.exe + ffprobe.exe next to CUTLY.exe (same folder), or put
echo ffmpeg on PATH, or set CUTLY_FFMPEG. CUTLY also checks .\ffmpeg\bin\ffmpeg.exe.
echo.
echo Verify with:  dist\CUTLY\CUTLY.exe --cli doctor
endlocal
