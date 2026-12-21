@echo off
REM Runs the panel on the built-in DSA815 simulator (no hardware needed).
cd /d "%~dp0"
python -m pip install -r requirements.txt --quiet
start "" pythonw dsa_panel.py --sim %*
