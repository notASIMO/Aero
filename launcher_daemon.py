"""Cold-start watchdog: pressing Alt+A while Aero is not running launches it straight into LIVE mode.
If Aero is already running, brings its window to top and ensures it expands into the War Room.
"""
import os
import sys
import time
import socket
import ctypes
from ctypes import wintypes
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
WINDOW_TITLE = "AeroOS_v8_GlassDeck"
LOG_FILE = os.path.join(BASE_DIR, "aero_watchdog.log")


def log(msg: str):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def get_aero_hwnd() -> int:
    u = ctypes.windll.user32
    hwnd = u.FindWindowW(None, WINDOW_TITLE)
    if hwnd and u.IsWindow(hwnd):
        return hwnd
    # Scan for any top-level window matching title
    found = 0
    def cb(h, _):
        nonlocal found
        n = u.GetWindowTextLengthW(h)
        if n > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(h, buf, n + 1)
            if "AeroOS" in buf.value or "GlassDeck" in buf.value:
                found = h
                return False
        return True
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(cb)
    u.EnumWindows(proc, 0)
    return found


def aero_running() -> bool:
    # 1. Check if window exists
    if get_aero_hwnd() != 0:
        return True
    # 2. Check lock port by active connection probe
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.15)
        s.connect(("127.0.0.1", AERO_LOCK_PORT))
        return True
    except Exception:
        return False
    finally:
        s.close()


def play_chime(high: bool = True):
    try:
        import winsound
        winsound.Beep(988 if high else 523, 85)
    except Exception:
        pass


_last_trigger = 0.0


def send_ipc_cmd(cmd: str) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.35)
        s.connect(("127.0.0.1", AERO_LOCK_PORT))
        s.sendall(cmd.encode("utf-8") + b"\n")
        return True
    except Exception:
        return False
    finally:
        s.close()


def activate_aero():
    global _last_trigger
    now = time.time()
    if now - _last_trigger < 1.0:
        return
    _last_trigger = now
    log("Alt+A hotkey received!")

    # 1. If Aero is running, send IPC message (main.py will chime and activate live listening)
    if send_ipc_cmd("ACTIVATE_LIVE"):
        log("Dispatched ACTIVATE_LIVE via IPC to running Aero instance.")
        hwnd = get_aero_hwnd()
        if hwnd:
            try:
                ctypes.windll.user32.ShowWindow(hwnd, 5)
                ctypes.windll.user32.BringWindowToTop(hwnd)
            except Exception:
                pass
        return

    # 2. If Aero is not running, cold-spawn it
    play_chime(high=True)
    log(f"Aero not running. Spawning: {PYW} {MAIN_PY}")
    try:
        subprocess.Popen([PYW, MAIN_PY, "--live"], cwd=BASE_DIR, creationflags=CREATE_NO_WINDOW)
        log("Spawned successfully into live mode.")
    except Exception as e:
        log(f"Spawn error: {e}")
        try:
            subprocess.Popen([sys.executable, MAIN_PY, "--live"], cwd=BASE_DIR, creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass


def run_watchdog():
    # Enforce single watchdog instance (exclusive bind on port 59422)
    _lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _lock.bind(("127.0.0.1", 59422))
    except OSError:
        log("Another watchdog instance is already holding port 59422. Exiting.")
        os._exit(0)

    log("Aero Watchdog active: Listening for [Alt+A] globally.")

    # Layer 1: keyboard library hook (low-level Windows WH_KEYBOARD_LL hook)
    try:
        import keyboard
        for hk in ("alt+a", "alt+space", "shift+alt+space"):
            keyboard.add_hotkey(hk, activate_aero)
        log("Layer 1: keyboard hook installed successfully.")
    except Exception as e:
        log(f"Layer 1 hook error: {e}")

    # Layer 2: RegisterHotKey in a background thread
    import threading
    def _reg_hotkey_thread():
        u = ctypes.windll.user32
        MOD_ALT, MOD_NOREPEAT, WM_HOTKEY = 0x1, 0x4000, 0x0312
        try:
            u.RegisterHotKey(None, 101, MOD_ALT | MOD_NOREPEAT, 0x41)  # Alt+A
        except Exception:
            pass
        msg = wintypes.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == WM_HOTKEY and msg.wParam == 101:
                activate_aero()

    threading.Thread(target=_reg_hotkey_thread, daemon=True).start()

    # Layer 3: Low-level GetAsyncKeyState polling loop (resilient fallback)
    u = ctypes.windll.user32
    down = lambda vk: bool(u.GetAsyncKeyState(vk) & 0x8000)
    prev_a = False
    while True:
        try:
            alt_down = down(0x12) or down(0xA4) or down(0xA5)
            a_down = down(0x41)
            if alt_down and a_down:
                if not prev_a:
                    activate_aero()
                prev_a = True
            else:
                prev_a = False
        except Exception:
            pass
        time.sleep(0.02)


if __name__ == "__main__":
    run_watchdog()
