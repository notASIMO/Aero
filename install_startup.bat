@echo off
cd /d "%~dp0"
set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
echo Set oWS = WScript.CreateObject("WScript.Shell") > "%TEMP%\CreateShortcut.vbs"
echo sLinkFile = "%STARTUP_DIR%\AeroWatchdog.lnk" >> "%TEMP%\CreateShortcut.vbs"
echo Set oLink = oWS.CreateShortcut(sLinkFile) >> "%TEMP%\CreateShortcut.vbs"
echo oLink.TargetPath = "%SystemRoot%\System32\wscript.exe" >> "%TEMP%\CreateShortcut.vbs"
echo oLink.Arguments = """%~dp0start_daemon.vbs""" >> "%TEMP%\CreateShortcut.vbs"
echo oLink.WorkingDirectory = "%~dp0" >> "%TEMP%\CreateShortcut.vbs"
echo oLink.Description = "Aero OS Cold-Start Watchdog" >> "%TEMP%\CreateShortcut.vbs"
echo oLink.Save >> "%TEMP%\CreateShortcut.vbs"
"%SystemRoot%\System32\cscript.exe" //nologo "%TEMP%\CreateShortcut.vbs"
del "%TEMP%\CreateShortcut.vbs"
echo [OK] Aero Alt+A Watchdog added to Windows Startup.
echo Running watchdog now in background...
start "" "%SystemRoot%\System32\wscript.exe" "%~dp0start_daemon.vbs"
echo Done!
pause

