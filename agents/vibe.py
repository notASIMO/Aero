import time
import ctypes
import subprocess
import webbrowser
import pyautogui
import pyperclip
import pygetwindow as gw
from config import CREATE_NO_WINDOW

def focus_window(keyword: str) -> bool:
    target = keyword.lower().strip()
    for win in gw.getAllWindows():
        if win.title and target in win.title.lower():
            try:
                if win.isMinimized:
                    win.restore()
                ctypes.windll.user32.keybd_event(0x12, 0, 0, 0)
                win.activate()
                ctypes.windll.user32.keybd_event(0x12, 0, 2, 0)
                time.sleep(0.3)
                return True
            except Exception:
                pass
    return False

def run_vibe(action: str, val: str = "", state_callback=None, war_room_callback=None) -> str:
    if state_callback: state_callback("VIBE", "OPS", f"{action} {val}".strip(), "#1DB954")

    try:
        from tools import execute_spotify_tool, execute_os_tool
        if action == "spotify":
            res = execute_spotify_tool("search_and_play" if val.strip() else "open", val.strip())
            if state_callback: state_callback("VIBE", "PLAYING" if val else "READY", val or "Spotify", "#1DB954")
            return res
        res = execute_os_tool(action, val)
        if state_callback: state_callback("VIBE", "DONE", action, "#00E676")
        return res
    except Exception:
        pass

    if action == "spotify":
        if not focus_window("Spotify"):
            subprocess.Popen("start spotify:", shell=True, creationflags=CREATE_NO_WINDOW)
            time.sleep(2.0)
            focus_window("Spotify")
        if val.strip():
            webbrowser.open(f"https://open.spotify.com/search/{val.strip()}")
            return f"Playing {val} on Spotify."
        return "Spotify focused."

    elif action == "media_play_pause": pyautogui.press("playpause")
    elif action == "media_next": pyautogui.press("nexttrack")
    elif action == "volume_up": pyautogui.press("volumeup")
    elif action == "volume_down": pyautogui.press("volumedown")
    elif action == "focus_app" and val:
        if not focus_window(val):
            subprocess.Popen(f"start {val}", shell=True, creationflags=CREATE_NO_WINDOW)

    if state_callback: state_callback("VIBE", "DONE", action, "#00E676")
    return f"Executed {action}"
