@echo off
rem Collect house 110 auction data every hour. Press Ctrl+C to stop.
cd /d "%~dp0"
python -m fah collect %*
pause
