@echo off
REM First run installs dependencies, then launches the panel.
REM Pass an address if needed:  run.bat --resource 192.168.1.50
cd /d "%~dp0"
python -m pip install -r requirements.txt --quiet
start "" pythonw dsa_panel.py %*
