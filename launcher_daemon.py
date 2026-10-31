"""Cold-start watchdog: pressing Alt+A while Aero is not running launches it straight into LIVE mode."""
import os
import sys
import time
import socket
import ctypes
import subprocess

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PYW = os.path.join(BASE_DIR, "venv", "Scripts", "pythonw.exe")
if not os.path.exists(PYW):
    PYW = os.path.join(BASE_DIR, "venv", "Scripts", "python.exe")
if not os.path.exists(PYW):
    PYW = sys.executable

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


def play_chime():
    try:
        import winsound
        winsound.Beep(880, 80)
    except Exception:
        pass


def run_watchdog():
    # single watchdog instance
    _lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _lock.bind(("127.0.0.1", 59422))
    except OSError:
        os._exit(0)

    u = ctypes.windll.user32
    last_boot = 0.0
    while True:
        try:
            # Check VK_MENU (0x12), VK_LMENU (0xA4), VK_RMENU (0xA5)
            alt_down = bool((u.GetAsyncKeyState(0x12) & 0x8000) or
                            (u.GetAsyncKeyState(0xA4) & 0x8000) or
                            (u.GetAsyncKeyState(0xA5) & 0x8000))
            a_down = bool(u.GetAsyncKeyState(0x41) & 0x8000)

            if alt_down and a_down:
                now = time.time()
                if (now - last_boot > 3.0) and not aero_running():
                    last_boot = now
                    play_chime()
                    subprocess.Popen([PYW, MAIN_PY, "--live"], cwd=BASE_DIR, creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass
        time.sleep(0.03)


if __name__ == "__main__":
    run_watchdog()
