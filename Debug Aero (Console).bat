@echo off
cd /d "%~dp0"
echo ========================================================
echo  AERO OS -- REAL-TIME VOICE COMMAND DECK & WATCHDOG
echo ========================================================
echo Starting background watchdog daemon...
start "Aero Watchdog" ".\venv\Scripts\pythonw.exe" launcher_daemon.py
echo Starting Aero OS in Live Mode...
".\venv\Scripts\python.exe" main.py --live
pause

