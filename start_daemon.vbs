Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "C:\Users\devan\Desktop\Aero"
WshShell.Run "C:\Users\devan\Desktop\Aero\venv\Scripts\pythonw.exe launcher_daemon.py", 0, False

