"""PyInstaller entry point for the CUTLY desktop app (Windows exe build).

Kept at repo root so PyInstaller can freeze the ``cutly`` package:
    pyinstaller --windowed --name CUTLY --collect-submodules cutly cutly_launcher.py
See build_windows.bat / README "Packaging".
"""
from cutly.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
