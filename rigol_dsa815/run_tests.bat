@echo off
REM Runs all the tests (simulator and fake network instrument, no hardware needed).
cd /d "%~dp0"
python -m pip install -r requirements.txt --quiet
python tests\test_meas.py || goto :fail
python tests\test_scpi_sim.py || goto :fail
python tests\test_visa_lan.py || goto :fail
python tests\test_panel_offscreen.py || goto :fail
python tests\test_panel_offscreen.py --lan || goto :fail
echo.
echo All tests passed.
pause
exit /b 0
:fail
echo.
echo A test FAILED (see above).
pause
exit /b 1
