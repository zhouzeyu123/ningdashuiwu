@echo off
setlocal
"%~dp0.venv-win\Scripts\python.exe" -B -X utf8 "%~dp0tools\check_x30_stops.py"
pause
