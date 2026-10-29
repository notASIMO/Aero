"""Cold-start watchdog: pressing Alt+A while Aero is not running launches it straight into LIVE mode."""
import os
import time
import socket
import ctypes
import subprocess

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PYW = os.path.join(BASE_DIR, "venv", "Scripts", "pythonw.exe")
MAIN_PY = os.path.join(BASE_DIR, "main.py")
CREATE_NO_WINDOW = 0x08000000
AERO_LOCK_PORT = 59421        # main.py holds this port while it is running


def aero_running() -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", AERO_LOCK_PORT))
        return False
    except OSError:
        return True
    finally:
        s.close()


def run_watchdog():
    # single watchdog instance
    _lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _lock.bind(("127.0.0.1", 59422))
    except OSError:
        os._exit(0)

    u = ctypes.windll.user32
    VK_MENU, VK_A = 0x12, 0x41
    last_boot = 0.0
    while True:
        try:
            if (u.GetAsyncKeyState(VK_MENU) & 0x8000) and (u.GetAsyncKeyState(VK_A) & 0x8000):
                if time.time() - last_boot > 4.0 and not aero_running():
                    last_boot = time.time()
                    subprocess.Popen([PYW, MAIN_PY, "--live"], cwd=BASE_DIR, creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass
        time.sleep(0.04)


if __name__ == "__main__":
    run_watchdog()
