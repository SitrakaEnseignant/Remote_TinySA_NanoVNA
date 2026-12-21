@echo off
REM Builds a single DSA815_Panel.exe in the dist folder.
cd /d "%~dp0"
python -m pip install -r requirements.txt pyinstaller --quiet
pyinstaller --noconfirm --onefile --windowed --exclude-module pkg_resources --hidden-import pyvisa_py --collect-submodules pyvisa_py --collect-data libusb_package --name DSA815_Panel dsa_panel.py
echo.
echo Done: dist\DSA815_Panel.exe
pause
