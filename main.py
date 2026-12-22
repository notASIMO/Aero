"""Aero OS v8 - frameless Dynamic Island / War Room shell, streaming voice engine, global hotkeys.

Voice pipeline (low latency, no prompt echo)
  mic (16 kHz, 30 ms frames) -> adaptive-noise-floor VAD with 450 ms pre-roll (first word never clipped)
  -> utterance gate (min voiced time) -> Groq Whisper (NO prompt parameter, verbose_json)
  -> hallucination filter (no_speech_prob / logprob / compression / repetition / TTS-echo)
  -> STANDBY: wake-word check ("Hey Aero" / "Jarvis")   LIVE: straight to the brain.
  The mic loop keeps running while Aero speaks, so speaking over it (barge-in) stops TTS instantly.

Hotkeys (global, registered with RegisterHotKey, polling fallback):
  Alt+A  live listening     Alt+T  focus quick type     Alt+S  standby     Alt+G  ghost     Alt+Q  hard kill (mic released)
"""
import os
import re
import sys
import io
import json
import math
import time
import wave
import array
import base64
import colorsys
import queue
import socket
import signal
import ctypes
import inspect
import asyncio
import difflib
import tempfile
import threading
import subprocess
from collections import deque
from ctypes import wintypes

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)

IS_WIN = sys.platform == "win32"
if IS_WIN:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    if sys.stdout is None or sys.stderr is None:  # pythonw.exe: keep crash output
        _rt = open(os.path.join(BASE_DIR, "aero_runtime.log"), "a", buffering=1, encoding="utf-8")
        sys.stdout = sys.stdout or _rt
        sys.stderr = sys.stderr or _rt

from brain import (process_directive, get_groq_key, save_groq_key, log_comms,
                   get_active_model_label, pick_stt_model, stt_candidates,
                   report_stt_result, stt_rate_limited, get_gemini_key, get_last_turn_traces,
                   reset_conversation, MODELS, GEMINI_BASE)
from tools import (get_active_timers, register_timer_callback, com_thread_scope,
                   arrange_windows, execute_antigravity_tool, execute_gemini_neon_tool)
import freefall_rt
import voice_engine

WINDOW_TITLE = "AeroOS_v8_GlassDeck"
PID_FILE = os.path.join(BASE_DIR, "aero.pid")
LOCK_PORT = 59421            # launcher_daemon.py checks this port to know Aero is running
TTS_VOICE = "en-US-ChristopherNeural"

STRONG_WAKE = {"aero", "jarvis", "aeros"}
WEAK_WAKE = {"arrow", "airo", "aro", "hero", "eros", "aeroh"}      # only valid after hey/ok/hi
WAKE_PREFIX = {"hey", "ok", "okay", "hi", "hello", "yo"}

AGENT_ROLES = {
    "AERO": "Voice router", "ATLAS": "LLM core", "NOVA": "VS Code",
    "SENTINEL": "PowerShell", "PULSE": "DOM / UIA", "VIBE": "Media & OS",
}

STATE = {
    "win": None, "hwnd": None, "expanded": False, "hovering": False,
    "listening": False, "speaking": False,
    "interrupt": threading.Event(), "mode": "STANDBY", "level": 0.0, "mic_ok": True,
    "mic_index": None, "mic_device": "",
    "started": time.time(), "route": "idle", "route_ok": False,
    "pill_text": "STANDBY  //  SAY 'HEY AERO' OR ALT+A",
    "status_title": "STANDBY // ALT+A OR SAY 'HEY AERO'",
    "subtitle": "Alt+A live | Alt+T type | Alt+S standby | Alt+G ghost | Alt+Q quit",
    "heard_text": "",
    "reply_text": "",
    "reply_hold_until": 0.0,
    "chat": [],
    "last_traces": [],
    "opacity": 0.78,
    "war_opacity": 0.88,
    "ghost": False,
    "persona": voice_engine.get_persona(),
    "pill_offset": [0, 0],
    "_ui_seq": 0,
    "toast": {"title": "", "subtitle": "", "kind": "DONE", "until": 0.0},
    "latency_ms": 0,
    "logs": ["[SYSTEM] Aero Galaxy HUD online. Alt+A live | Alt+T type | Alt+S standby | Alt+G ghost | Alt+Q quit."],
    "agents": {k: {"status": "STANDBY" if k == "AERO" else "IDLE", "task": v, "runs": 0, "last_ms": 0, "ts": 0.0}
               for k, v in AGENT_ROLES.items()},
    "media": {
        "active": False, "playing": False, "title": "", "artist": "", "album": "",
        "position": 0.0, "duration": 0.0, "thumbnail": "", "c1": "", "c2": "",
    },
}
UTT_Q: "queue.Queue[tuple[str, object]]" = queue.Queue(maxsize=3)
LAST_SPOKEN = {"text": "", "end": 0.0}
_MEDIA_ART_CACHE: dict[tuple[str, str, str], dict] = {}
_media_cache_lock = threading.Lock()
_MEDIA_THUMB_FAIL_UNTIL: dict[tuple[str, str, str], float] = {}
_MIC_CACHE_LOCK = threading.Lock()
_MIC_CACHE: dict = {"devs": [], "ts": 0.0}
_ui_lock = threading.RLock()
_geo_lock = threading.RLock()
_tts_lock = threading.Lock()
_chat_lock = threading.Lock()
_toggle_lock = threading.Lock()
_env_lock = threading.Lock()
_tts_cancel_lock = threading.Lock()
_tts_cancel_seq = 0
_last_ghost_toggle = 0.0
_last_applied_alpha: int | None = None
_last_applied_alpha_hwnd: int = 0
_lock_sock = None
ENGINE = None


_WIN_GDI32 = None
_WIN_USER32 = None
if IS_WIN:
    try:
        _WIN_USER32 = ctypes.WinDLL("user32", use_last_error=True)
        _WIN_USER32.GetDC.argtypes = [wintypes.HWND]
        _WIN_USER32.GetDC.restype = wintypes.HDC
        _WIN_USER32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        _WIN_USER32.ReleaseDC.restype = ctypes.c_int
        _WIN_USER32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
        _WIN_USER32.SetWindowRgn.restype = ctypes.c_int
        _WIN_GDI32 = ctypes.WinDLL("gdi32", use_last_error=True)
        _WIN_GDI32.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
        _WIN_GDI32.GetDeviceCaps.restype = ctypes.c_int
        _WIN_GDI32.CreateRoundRectRgn.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int
        ]
        _WIN_GDI32.CreateRoundRectRgn.restype = wintypes.HRGN
        _WIN_GDI32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        _WIN_GDI32.DeleteObject.restype = wintypes.BOOL
    except Exception:
        _WIN_GDI32 = None
        _WIN_USER32 = None


def _interrupt_tts():
    """Signal TTS cancellation cleanly and bump cancel epoch for queued turns."""
    global _tts_cancel_seq
    with _tts_cancel_lock:
        _tts_cancel_seq += 1
        STATE["interrupt"].set()


# ----------------------------------------------------------------------------
# Single instance + shutdown
# ----------------------------------------------------------------------------
def _kill_previous_instance():
    try:
        with open(PID_FILE) as f:
            old = int(f.read().strip())
        if old == os.getpid():
            return
        import psutil
        p = psutil.Process(old)
        if any("main.py" in part for part in p.cmdline()):
            p.kill()
    except Exception:
        pass


def acquire_instance_lock() -> bool:
    global _lock_sock
    for i in range(25):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", LOCK_PORT))
            s.listen(5)
            _lock_sock = s
            with open(PID_FILE, "w") as f:
                f.write(str(os.getpid()))
            return True
        except OSError:
            s.close()
            if i == 0:
                _kill_previous_instance()
            time.sleep(0.15)
    return False


def _ipc_server():
    """Background listener on port 59421 for instant triggers from launcher_daemon."""
    global _lock_sock
    if not _lock_sock:
        return
    while True:
        try:
            conn, _ = _lock_sock.accept()
            with conn:
                raw = conn.recv(64)
                if not raw:
                    continue
                cmd = raw.decode("utf-8", errors="ignore").strip()
                if cmd == "ACTIVATE_LIVE":
                    threading.Thread(target=lambda: switch_to_live_listen(expand=False), daemon=True).start()
                elif cmd == "TOGGLE_DECK":
                    threading.Thread(target=toggle_deck, daemon=True).start()
                elif cmd == "STANDBY":
                    threading.Thread(target=switch_to_standby, daemon=True).start()
                elif cmd == "KILL":
                    threading.Thread(target=hard_kill_aero, daemon=True).start()
        except Exception:
            time.sleep(0.1)


def hard_kill_aero():
    """Alt+Q: release mic + audio, drop locks, exit immediately."""
    try:
        _interrupt_tts()
    except Exception:
        pass
    try:
        cleanup_stale_audio()
    except Exception:
        pass
    try:
        if ENGINE:
            ENGINE.stop()
    except Exception:
        pass
    try:
        import pygame
        pygame.mixer.quit()
    except Exception:
        pass
    try:
        if "overlay" in sys.modules:
            sys.modules["overlay"].shutdown_overlay()
    except Exception:
        pass
    try:
        with _held_lock:
            if _HELD_UTT["timer"]:
                _HELD_UTT["timer"].cancel()
            _HELD_UTT["text"] = ""
            _HELD_UTT["timer"] = None
    except Exception:
        pass
    for p in (PID_FILE,):
        try:
            os.remove(p)
        except Exception:
            pass
    try:
        if _lock_sock:
            _lock_sock.close()
    except Exception:
        pass
    os._exit(0)


def play_ui_chime(high: bool = True):
    try:
        import winsound
        winsound.Beep(988 if high else 523, 70)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# Window geometry (Win32): pill at top-centre <-> war room dead-centre, animated
# ----------------------------------------------------------------------------
def find_process_hwnd() -> int:
    u = ctypes.windll.user32
    if STATE.get("hwnd") and u.IsWindow(STATE["hwnd"]):
        return STATE["hwnd"]
    hwnd = u.FindWindowW(None, WINDOW_TITLE)
    if hwnd and u.IsWindow(hwnd):
        STATE["hwnd"] = hwnd
        return hwnd
    my_pid = os.getpid()
    found = 0
    def enum_cb(h, _):
        nonlocal found
        if not u.IsWindowVisible(h):
            return True
        p = wintypes.DWORD()
        u.GetWindowThreadProcessId(h, ctypes.byref(p))
        if p.value == my_pid:
            rc = wintypes.RECT()
            u.GetWindowRect(h, ctypes.byref(rc))
            if (rc.right - rc.left) > 60 and (rc.bottom - rc.top) > 20:
                found = h
                return False
        return True
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(enum_cb)
    u.EnumWindows(proc, 0)
    if found:
        STATE["hwnd"] = found
        return found
    return 0


def get_dpi_scale() -> float:
    try:
        u = _WIN_USER32 or ctypes.windll.user32
        if hasattr(u, "GetDpiForSystem"):
            dpi = u.GetDpiForSystem()
            if dpi:
                return max(1.0, dpi / 96.0)
        hdc = u.GetDC(0)
        dpi = (_WIN_GDI32 or ctypes.windll.gdi32).GetDeviceCaps(hdc, 88)
        u.ReleaseDC(0, hdc)
        return max(1.0, dpi / 96.0)
    except Exception:
        return 1.0


def apply_toolwindow_and_topmost(hwnd: int, frame_changed: bool = False):
    global _last_applied_alpha, _last_applied_alpha_hwnd
    if not hwnd or not IS_WIN:
        return
    with _geo_lock:
        u = ctypes.windll.user32
        ex = u.GetWindowLongW(hwnd, -20)
        # Strip WS_EX_APPWINDOW (0x40000), apply WS_EX_TOOLWINDOW (0x80) + WS_EX_LAYERED (0x80000)
        # Manage WS_EX_TRANSPARENT (0x20) only when ghost mode is active AND War Room is collapsed
        should_ghost = bool(STATE.get("ghost", False)) and not bool(STATE.get("expanded", False))
        target_ex = (ex & ~0x00040000) | 0x00000080 | 0x00080000
        if should_ghost:
            target_ex |= 0x00000020
        else:
            target_ex &= ~0x00000020
        need_style = (ex != target_ex)
        if need_style:
            u.SetWindowLongW(hwnd, -20, target_ex)
        cloaked = is_window_cloaked(hwnd)
        if cloaked:
            u.ShowWindow(hwnd, 0)   # SW_HIDE releases stale virtual desktop binding
            u.ShowWindow(hwnd, 8)   # SW_SHOWNA re-binds onto active desktop without stealing focus
            _last_applied_alpha = None
            _last_applied_alpha_hwnd = 0
        not_topmost = not bool(ex & 0x00000008)  # WS_EX_TOPMOST
        if need_style or frame_changed or cloaked or not_topmost:
            flags = 0x0073 if (need_style or frame_changed) else 0x0013
            u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, flags)
        if cloaked:
            set_window_opacity(desired_opacity(), force=True)


def is_window_cloaked(hwnd: int) -> bool:
    try:
        val = wintypes.DWORD()
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(val), ctypes.sizeof(val))
        return res == 0 and bool(val.value)
    except Exception:
        return False


def set_window_opacity(alpha: float, force: bool = False):
    global _last_applied_alpha, _last_applied_alpha_hwnd
    with _geo_lock:
        hwnd = find_process_hwnd()
        if not hwnd:
            return
        byte_alpha = int(round(max(0.25, min(1.0, float(alpha))) * 255))
        if not force and _last_applied_alpha == byte_alpha and _last_applied_alpha_hwnd == hwnd:
            return
        u = ctypes.windll.user32
        style = u.GetWindowLongW(hwnd, -20)
        if not (style & 0x00080000):
            u.SetWindowLongW(hwnd, -20, style | 0x00080000)  # WS_EX_LAYERED
        u.SetLayeredWindowAttributes(hwnd, 0, byte_alpha, 0x2)
        _last_applied_alpha = byte_alpha
        _last_applied_alpha_hwnd = hwnd


def set_ghost_mode(enabled: bool | None = None):
    """Toggle or set WS_EX_TRANSPARENT ghost click-through mode for the floating pill."""
    global _last_ghost_toggle
    with _toggle_lock:
        now = time.time()
        if enabled is None and now - _last_ghost_toggle < 0.35:
            return
        _last_ghost_toggle = now
        new_val = (not bool(STATE.get("ghost", False))) if enabled is None else bool(enabled)
        STATE["ghost"] = new_val
        if new_val and STATE.get("hovering") and not STATE.get("expanded"):
            STATE["hovering"] = False
    with _geo_lock:
        hwnd = find_process_hwnd()
        if hwnd and IS_WIN:
            apply_toolwindow_and_topmost(hwnd, frame_changed=True)
            set_window_opacity(desired_opacity(), force=True)
    if not STATE.get("expanded"):
        threading.Thread(target=refresh_pill_geometry, args=(False,), daemon=True).start()
    add_log("SYSTEM", f"Ghost click-through {'ON (Alt+G to exit)' if new_val else 'OFF'}.")
    show_toast(
        "GHOST ON" if new_val else "GHOST OFF",
        "Clicks pass through (Alt+G)" if new_val else "Interactive glass restored",
        "DONE",
        1.8,
    )


def _get_work_area() -> tuple[int, int, int, int]:
    """Return the primary monitor desktop work area (excluding Windows taskbar)."""
    u = ctypes.windll.user32
    sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    try:
        rc = wintypes.RECT()
        if u.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0):
            ww, wh = int(rc.right - rc.left), int(rc.bottom - rc.top)
            if ww > 200 and wh > 200:
                return int(rc.left), int(rc.top), ww, wh
    except Exception:
        pass
    return 0, 0, sw, sh


def _bring_window_to_front(hwnd: int):
    """Reliably bring the Aero window to foreground even when triggered via global hotkey."""
    if not hwnd or not IS_WIN:
        return
    u = ctypes.windll.user32
    try:
        fg = u.GetForegroundWindow()
        if fg == hwnd and not u.IsIconic(hwnd):
            return
        fg_tid = u.GetWindowThreadProcessId(fg, None) if fg else 0
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(u.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            if u.IsIconic(hwnd):
                u.ShowWindow(hwnd, 9)  # SW_RESTORE
            else:
                u.ShowWindow(hwnd, 5)
            u.BringWindowToTop(hwnd)
            u.SetForegroundWindow(hwnd)
        finally:
            if attached:
                u.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        pass


def _target_rect(expand: bool = False, hover: bool = False, has_media: bool = False, listening: bool = False, has_toast: bool = False):
    u = ctypes.windll.user32
    sw, sh, k = u.GetSystemMetrics(0), u.GetSystemMetrics(1), get_dpi_scale()
    if expand:
        # Fullscreen Galaxy War Room HUD spanning desktop work area (never covers taskbar)
        wx, wy, ww, wh = _get_work_area()
        return wx, wy, ww, wh, int(12 * k)
    if hover:
        # Apple Dynamic Island Expanded Dropdown Card
        w, h = int(420 * k), int(164 * k)
        r = int(28 * k)
    elif has_toast:
        # Compact pill + anchored DONE / TIMER dropdown toast card
        w, h = int(380 * k), int(72 * k)
        r = int(20 * k)
    elif listening and has_media:
        # Dynamic Island Live Listening + Active Track Pill
        w, h = int(380 * k), int(38 * k)
        r = h // 2
    elif listening:
        # Dynamic Island Live Listening Pill (emerald with voice waves)
        w, h = int(340 * k), int(38 * k)
        r = h // 2
    elif has_media:
        # Dynamic Island Playing Media Pill (with waveform and song info)
        w, h = int(360 * k), int(38 * k)
        r = h // 2
    else:
        # Dynamic Island Compact Idle Pill
        w, h = int(300 * k), int(36 * k)
        r = h // 2
    off = STATE.get("pill_offset") or [0, 0]
    try:
        ox, oy = int(off[0]), int(off[1])
    except Exception:
        ox, oy = 0, 0
    bx, by = (sw - w) // 2, int(6 * k)
    tx = max(0, min(max(0, sw - w), bx + ox))
    ty = max(0, min(max(0, sh - h), by + oy))
    return tx, ty, w, h, r


def _apply_rect(hwnd, x, y, w, h, r, dwm_round: bool = False):
    u = _WIN_USER32 or ctypes.windll.user32
    g = _WIN_GDI32 or ctypes.windll.gdi32
    ctypes.windll.user32.MoveWindow(hwnd, int(x), int(y), int(w), int(h), True)
    if dwm_round:
        u.SetWindowRgn(hwnd, 0, True)
        try:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)
        except Exception:
            pass
    else:
        try:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(1)), 4)
        except Exception:
            pass
        rgn = g.CreateRoundRectRgn(0, 0, int(w) + 1, int(h) + 1, int(r) * 2, int(r) * 2)
        if rgn and not u.SetWindowRgn(hwnd, rgn, True):
            g.DeleteObject(rgn)


def _toast_active(now: float | None = None) -> bool:
    with _ui_lock:
        t = dict(STATE.get("toast") or {})
    return bool(t.get("title") and (now or time.time()) < t.get("until", 0.0))


def desired_opacity() -> float:
    with _ui_lock:
        ghost = bool(STATE.get("ghost"))
        expanded = bool(STATE["expanded"])
        hovering = bool(STATE.get("hovering"))
        listening = bool(STATE["listening"])
        mode = STATE["mode"]
        war_op = float(STATE.get("war_opacity", 0.88))
        pill_op = float(STATE.get("opacity", 0.74))
    if ghost and not expanded:
        return 0.48
    if expanded:
        return max(0.35, min(0.98, war_op))
    if hovering:
        return 0.90
    if listening or mode != "STANDBY" or _toast_active():
        return 0.84
    return max(0.35, min(0.95, pill_op))


def apply_win32_geometry(expand: bool = False, hover: bool = False, animate: bool = True):
    with _geo_lock:
        was_expanded = STATE["expanded"]
        was_hover = STATE.get("hovering", False)
        with _ui_lock:
            was_media = bool(STATE.get("media", {}).get("active", False))
        was_listening = bool(STATE.get("listening", False))

        STATE["expanded"] = bool(expand)
        STATE["hovering"] = bool(hover)
        hwnd = find_process_hwnd()
        if not hwnd:
            return
        apply_toolwindow_and_topmost(hwnd, frame_changed=(was_expanded != bool(expand)))
        with _ui_lock:
            has_media = bool(STATE.get("media", {}).get("active", False))
        is_listening = bool(STATE.get("listening", False))
        has_toast = _toast_active()
        tx, ty, tw, th, tr = _target_rect(expand, hover, has_media, is_listening, has_toast)
        rc = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rc))
        cx, cy, cw, ch = rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top
        cr = _target_rect(was_expanded, was_hover, was_media, was_listening, False)[4]
        set_window_opacity(desired_opacity())
        if animate and cw > 0 and (cx, cy, cw, ch) != (tx, ty, tw, th):
            for t in (0.45, 0.85):
                _apply_rect(hwnd, cx + (tx - cx) * t, cy + (ty - cy) * t,
                            cw + (tw - cw) * t, ch + (th - ch) * t, cr + (tr - cr) * t, dwm_round=bool(expand))
                time.sleep(0.016)
        _apply_rect(hwnd, tx, ty, tw, th, tr, dwm_round=bool(expand))
    push_ui()


# ----------------------------------------------------------------------------
# UI state sync
# ----------------------------------------------------------------------------
def _append_chat(role: str, text: str, source: str = "voice", model: str = "", ms: int = 0, traces=None) -> dict | None:
    clean = str(text or "").strip()
    if not clean:
        return None
    with _chat_lock:
        STATE["_ui_seq"] = int(STATE.get("_ui_seq", 0)) + 1
        item = {
            "id": STATE["_ui_seq"],
            "role": role,
            "source": source,
            "text": clean,
            "ts": time.strftime("%H:%M:%S"),
            "model": str(model or ""),
            "ms": int(ms or 0),
            "traces": [dict(t) for t in (traces or [])][:8],
        }
        chat = STATE.setdefault("chat", [])
        chat.append(item)
        if len(chat) > 60:
            del chat[:-60]
    return item


def push_ui():
    win = STATE.get("win")
    if not win:
        return
    if IS_WIN:
        set_window_opacity(desired_opacity())
    now = time.time()
    try:
        timers_out = get_active_timers()
    except Exception:
        timers_out = []
    with _chat_lock:
        chat_snapshot = list(STATE.get("chat", [])[-60:])
        ui_seq = int(STATE.get("_ui_seq", 0))
    provider_lbl = get_active_model_label() if (get_groq_key() or get_gemini_key()) else "PASTE GSK_ / AIZA KEY"
    with _ui_lock:
        toast_data = dict(STATE.get("toast") or {})
        toast_out = toast_data if now < toast_data.get("until", 0.0) else {"title": "", "subtitle": "", "kind": "DONE", "until": 0.0}
        agents_out = {k: {"status": v["status"], "task": v["task"], "runs": v["runs"], "last_ms": v["last_ms"]}
                      for k, v in STATE["agents"].items()}
        logs_out = list(STATE["logs"][-40:])
        media_out = dict(STATE.get("media") or {
            "active": False, "playing": False, "title": "", "artist": "", "album": "",
            "position": 0.0, "duration": 0.0, "thumbnail": "", "c1": "", "c2": "",
        })
        payload = json.dumps({
            "expanded": STATE["expanded"], "hovering": STATE.get("hovering", False),
            "listening": bool(STATE.get("listening", False)),
            "speaking": bool(STATE.get("speaking", False)),
            "mode": STATE["mode"], "pill_text": STATE["pill_text"],
            "status_title": STATE["status_title"], "subtitle": STATE["subtitle"],
            "heard_text": STATE.get("heard_text", ""),
            "reply_text": STATE.get("reply_text", ""),
            "reply_hold": now < float(STATE.get("reply_hold_until", 0.0) or 0.0),
            "ghost": bool(STATE.get("ghost", False)),
            "opacity": float(STATE.get("opacity", 0.78)),
            "war_opacity": float(STATE.get("war_opacity", 0.88)),
            "persona": STATE.get("persona", voice_engine.get_persona()),
            "last_traces": list(STATE.get("last_traces", [])),
            "chat": chat_snapshot,
            "ui_seq": ui_seq,
            "toast": toast_out,
            "timers": timers_out,
            "provider": provider_lbl,
            "latency_ms": STATE["latency_ms"], "route": STATE["route"],
            "mic_ok": STATE["mic_ok"], "mic_device": STATE.get("mic_device", ""),
            "uptime": int(now - STATE["started"]),
            "agents": agents_out,
            "logs": logs_out,
            "media": media_out,
        })
    try:
        win.evaluate_js(f"window.syncStateFromPython&&window.syncStateFromPython({payload});")
    except Exception:
        pass


def add_log(tag: str, msg: str):
    with _ui_lock:
        STATE["logs"].append(f"[{time.strftime('%H:%M:%S')}] [{tag}] {msg}")
        del STATE["logs"][:-40]


def set_agent(name: str, status: str, task: str = ""):
    with _ui_lock:
        a = STATE["agents"].get(name)
        if a:
            a["status"], a["ts"] = status, time.time()
            if task:
                a["task"] = task[:52]


def refresh_pill_geometry(animate: bool = True):
    """Safely update compact pill bounds under _geo_lock without clobbering expanded or hovered state."""
    with _geo_lock:
        if STATE["expanded"] or STATE.get("hovering"):
            return
        hwnd = find_process_hwnd()
        if not hwnd:
            return
        apply_toolwindow_and_topmost(hwnd, frame_changed=False)
        with _ui_lock:
            has_media = bool(STATE.get("media", {}).get("active", False))
        is_listening = bool(STATE.get("listening", False))
        has_toast = _toast_active()
        tx, ty, tw, th, tr = _target_rect(False, False, has_media, is_listening, has_toast)
        set_window_opacity(desired_opacity())
        rc = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rc))
        cx, cy, cw, ch = rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top
        if animate and cw > 0 and (cx, cy, cw, ch) != (tx, ty, tw, th):
            for t in (0.45, 0.85):
                _apply_rect(hwnd, cx + (tx - cx) * t, cy + (ty - cy) * t,
                            cw + (tw - cw) * t, ch + (th - ch) * t, tr, dwm_round=False)
                time.sleep(0.016)
        _apply_rect(hwnd, tx, ty, tw, th, tr, dwm_round=False)


def show_toast(title: str, subtitle: str = "", kind: str = "DONE", duration: float = 3.2):
    with _ui_lock:
        STATE["toast"] = {
            "title": (title or "DONE")[:44],
            "subtitle": (subtitle or "")[:72],
            "kind": (kind or "DONE").upper(),
            "until": time.time() + max(0.8, duration),
        }
    threading.Thread(target=refresh_pill_geometry, args=(True,), daemon=True).start()
    push_ui()


def _on_timer_complete(label: str, secs: int):
    add_log("TIMER", f"Finished: {label} ({secs}s)")
    show_toast("TIMER DONE", f"{label} completed", "TIMER", 4.8)
    threading.Thread(target=play_ui_chime, args=(True,), daemon=True).start()
    is_mm = (voice_engine.get_persona() == "miss_minutes")
    msg = f"Sugar, your {label} timer is up." if is_mm else f"Sir, your {label} timer is complete."
    threading.Thread(target=speak_sync, args=(msg, True), daemon=True).start()


def update_agent_cb(dept: str, status: str, task: str, latency_ms: int = 0, provider: str = ""):
    with _ui_lock:
        if dept in STATE["agents"]:
            a = STATE["agents"][dept]
            if status == "EXECUTING":
                a["runs"] += 1
                STATE["route"] = f"AERO > {dept} :: {task[:46]}"
                STATE["mode"] = "ACTING"
                STATE["status_title"] = f"{dept} // ACTING"
                STATE["subtitle"] = task[:60]
                STATE["pill_text"] = f"{dept} :: {task[:30]}"
            elif status == "DONE" and dept != "ATLAS":
                STATE["route_ok"] = True
            elif status == "ERROR":
                STATE["route_ok"] = False
            a["last_ms"] = latency_ms or a["last_ms"]
            set_agent(dept, status, task)
        if latency_ms:
            STATE["latency_ms"] = latency_ms
    push_ui()


def collapse_for_action_cb():
    if STATE["expanded"]:
        apply_win32_geometry(False)
        push_ui()


def set_mode(mode: str, title: str = "", subtitle: str = "", pill: str = ""):
    with _ui_lock:
        STATE["mode"] = mode
        if title:
            STATE["status_title"] = title
        if subtitle:
            STATE["subtitle"] = subtitle
        if pill:
            STATE["pill_text"] = pill
    push_ui()


def switch_to_standby():
    with _toggle_lock:
        _interrupt_tts()
        STATE["listening"] = False
        STATE["heard_text"] = ""
        STATE["reply_text"] = ""
        STATE["reply_hold_until"] = 0.0
    with _held_lock:
        if _HELD_UTT["timer"]:
            _HELD_UTT["timer"].cancel()
        _HELD_UTT["text"] = ""
        _HELD_UTT["timer"] = None
    try:
        freefall_rt.set_screen_capture_active(False)
    except Exception:
        pass
    set_agent("AERO", "STANDBY", "Wake-word passive mode")
    add_log("SYSTEM", "Standby (Alt+S).")
    set_mode("STANDBY", "STANDBY // SAY 'HEY AERO' OR ALT+A", "Listening passively for the wake word",
             "STANDBY  //  SAY 'HEY AERO' OR ALT+A")
    threading.Thread(target=play_ui_chime, args=(False,), daemon=True).start()
    apply_win32_geometry(False)


_last_deck_toggle = 0.0
_last_live_trigger = 0.0


def cleanup_stale_audio():
    import glob
    for pat in (
        os.path.join(BASE_DIR, "tts_*.mp3"),
        os.path.join(tempfile.gettempdir(), "aero_edge_*.mp3"),
    ):
        for p in glob.glob(pat):
            try:
                os.remove(p)
            except Exception:
                pass


def toggle_deck():
    global _last_deck_toggle
    with _toggle_lock:
        now = time.time()
        if now - _last_deck_toggle < 0.35:
            return
        _last_deck_toggle = now
        new_expand = not STATE["expanded"]
    apply_win32_geometry(expand=new_expand)
    if new_expand:
        hwnd = find_process_hwnd()
        _bring_window_to_front(hwnd)


def switch_to_live_listen(expand: bool = False):
    global _last_live_trigger
    with _toggle_lock:
        now = time.time()
        if now - _last_live_trigger < 0.35 and STATE["listening"] and STATE["expanded"] == bool(expand):
            return
        _last_live_trigger = now
        _interrupt_tts()                  # barge-in over any speech
        STATE["listening"] = True
        STATE["heard_text"] = ""
        STATE["reply_text"] = ""
        STATE["reply_hold_until"] = 0.0
    try:
        freefall_rt.set_screen_capture_active(True)
        freefall_rt.trigger_screen_burst(1.5)
    except Exception:
        pass
    set_agent("AERO", "LISTENING", "Live continuous conversation")
    add_log("SYSTEM", "Live listening (Alt+A).")
    set_mode("LISTENING", "LIVE // SPEAK FREELY", "Hands-free. Alt+S or 'go to standby' to stop",
             "LIVE  //  SPEAK FREELY")
    threading.Thread(target=play_ui_chime, args=(True,), daemon=True).start()
    apply_win32_geometry(expand=bool(expand))
    hwnd = find_process_hwnd()
    if hwnd:
        if expand:
            _bring_window_to_front(hwnd)
        try:
            ctypes.windll.user32.ShowWindow(hwnd, 8)  # SW_SHOWNA keeps user's target app focused
            ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0013)
        except Exception:
            pass


# ----------------------------------------------------------------------------
# Speech output (sentence-pipelined edge-tts, SAPI fallback, interruptible)
# ----------------------------------------------------------------------------
def _split_sentences(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text.strip()) if p.strip()]
    merged: list[str] = []
    for p in parts:
        if merged and len(merged[-1]) < 24:
            merged[-1] += " " + p
        else:
            merged.append(p)
    return merged or [text]


def _synth(sentence: str) -> str:
    import edge_tts
    path = os.path.join(BASE_DIR, f"tts_{int(time.time() * 1000)}_{threading.get_ident()}.mp3")
    asyncio.run(edge_tts.Communicate(sentence, TTS_VOICE, rate="+20%").save(path))
    return path


_PS_EXE = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"


def _sapi_speak(text: str, on_start=None):
    clean = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text).strip()
    if not clean:
        return
    exe = _PS_EXE if os.path.exists(_PS_EXE) else "powershell"
    ps_cmd = "Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; $t = [Console]::In.ReadToEnd(); if ($t) { $s.Speak($t) }"
    p = subprocess.Popen([exe, "-NoProfile", "-Command", ps_cmd],
                         stdin=subprocess.PIPE,
                         creationflags=0x08000000)
    if callable(on_start):
        try:
            on_start()
        except Exception:
            pass
    try:
        p.stdin.write(clean.encode("utf-8"))
        p.stdin.close()
    except Exception:
        pass
    while p.poll() is None:
        if STATE["interrupt"].is_set():
            p.kill()
            return
        time.sleep(0.05)


def speak_sync(text: str, priority: bool = False, traces=None, model: str = "", latency_ms: int = 0, cancel_seq: int | None = None):
    if not text:
        return
    raw_text = str(text).strip()
    clean = re.sub(r"[*#`_~]", "", raw_text).strip()
    if not clean:
        return
    display_text = raw_text or clean
    used_model = model or get_active_model_label()
    used_ms = latency_ms if latency_ms else STATE.get("latency_ms", 0)

    def _cancelled_before_start() -> bool:
        if priority:
            return False
        if STATE["interrupt"].is_set() or not UTT_Q.empty():
            return True
        if cancel_seq is not None and cancel_seq != _tts_cancel_seq:
            return True
        return False

    is_stale_turn = lambda: (not priority) and (cancel_seq is not None and cancel_seq != _tts_cancel_seq)

    if _cancelled_before_start():
        _append_chat("assistant", display_text, source="voice", model=used_model, ms=used_ms, traces=traces)
        if not is_stale_turn():
            with _ui_lock:
                STATE["reply_text"] = clean
                STATE["reply_hold_until"] = time.time() + 6.5
                cur_mode = STATE["mode"]
                is_list = STATE["listening"]
            if cur_mode in ("THINKING", "ACTING"):
                set_mode("LISTENING" if is_list else "STANDBY")
            else:
                push_ui()
        return

    with _tts_lock:
        if priority:
            STATE["interrupt"].clear()
        elif _cancelled_before_start():
            _append_chat("assistant", display_text, source="voice", model=used_model, ms=used_ms, traces=traces)
            if not is_stale_turn():
                with _ui_lock:
                    STATE["reply_text"] = clean
                    STATE["reply_hold_until"] = time.time() + 6.5
                    cur_mode = STATE["mode"]
                    is_list = STATE["listening"]
                if cur_mode in ("THINKING", "ACTING"):
                    set_mode("LISTENING" if is_list else "STANDBY")
                else:
                    push_ui()
            return

        with _ui_lock:
            STATE["reply_text"] = clean
            STATE["reply_hold_until"] = time.time() + 6.5

        started_lock = threading.Lock()
        flags = {"started": False, "chat_logged": False}

        def _ensure_chat_logged():
            with started_lock:
                if flags["chat_logged"]:
                    return
                flags["chat_logged"] = True
            _append_chat("assistant", display_text, source="voice", model=used_model, ms=used_ms, traces=traces)

        def _on_start():
            with started_lock:
                if flags["started"]:
                    return
                flags["started"] = True
            with _ui_lock:
                STATE["speaking"] = True
                STATE["reply_text"] = clean
                STATE["reply_hold_until"] = time.time() + 6.5
            _ensure_chat_logged()
            set_agent("AERO", "SPEAKING", clean)
            add_log("AERO", clean)
            set_mode("SPEAKING", "AERO // SPEAKING", clean, f"AERO  //  {clean[:36]}")

        def _on_err(err_msg: str):
            log_comms("TTS_ERR", err_msg)
            add_log("TTS", err_msg[:80])

        try:
            ok = voice_engine.speak_text(
                clean,
                interrupt_event=STATE["interrupt"],
                on_audio_start=_on_start,
                on_error=_on_err,
            )
            if not ok and not STATE["interrupt"].is_set():
                _sapi_speak(clean, on_start=_on_start)
        except Exception as e:
            log_comms("TTS_ERR", str(e))
            if not STATE["interrupt"].is_set():
                try:
                    _sapi_speak(clean, on_start=_on_start)
                except Exception:
                    pass
        finally:
            if not flags["started"]:
                add_log("AERO", clean)
            _ensure_chat_logged()
            with _ui_lock:
                STATE["speaking"] = False
                stale_now = is_stale_turn()
                if not stale_now:
                    STATE["heard_text"] = ""
                    STATE["reply_text"] = clean
                    STATE["reply_hold_until"] = time.time() + 6.5
                if flags["started"]:
                    LAST_SPOKEN.update(text=clean, end=time.time())
                cur_mode = STATE.get("mode")
                is_list = STATE["listening"]
            if flags["started"] and ENGINE:
                ENGINE.mute_until = time.time() + 0.8       # ignore the speaker tail
            if not stale_now:
                if cur_mode == "SPEAKING":
                    if is_list:
                        set_agent("AERO", "LISTENING", "Live continuous conversation")
                        set_mode("LISTENING", "LIVE // SPEAK FREELY", "", "LIVE  //  SPEAK FREELY")
                    else:
                        set_agent("AERO", "STANDBY", "Wake-word passive mode")
                        set_mode("STANDBY", "STANDBY // SAY 'HEY AERO' OR ALT+A", "", "STANDBY  //  SAY 'HEY AERO' OR ALT+A")
                else:
                    push_ui()


def _rm(path: str):
    try:
        os.remove(path)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# Turn handling
# ----------------------------------------------------------------------------
_STOP_WORDS = {"stop", "stop talking", "be quiet", "quiet", "cancel", "shut up", "enough"}


def execute_turn(heard: str, source: str = "voice"):
    low = heard.lower().strip(" .,!?")
    if low in _STOP_WORDS:
        _interrupt_tts()
        return
    _interrupt_tts()
    is_mm = (voice_engine.get_persona() == "miss_minutes")
    if any(k in low for k in ("go to standby", "enter standby", "standby mode", "go to sleep", "stop listening")) or low == "standby":
        _append_chat("user", heard, source=source)
        speak_sync("Alrighty then, going on standby, sugar." if is_mm else "Standing by, sir.", priority=True)
        switch_to_standby()
        return
    COLLAPSE_TRIGGERS = (
        "minimize war room", "collapse war room", "close war room", "hide war room",
        "minimize warroom", "collapse warroom", "close warroom",
        "minimize deck", "collapse deck", "close deck",
        "minimize the deck", "collapse the deck", "close the deck",
        "island mode", "back to island", "go to island", "switch to island",
        "open island", "collapse aero",
    )
    EXPAND_TRIGGERS = (
        "expand war room", "open war room", "show war room", "expand aero", "open glass deck",
        "expand deck", "open deck", "show deck", "expand the deck", "open the deck", "show the deck",
        "expand yourself", "expand dynamic island",
        "show warroom", "open warroom", "expand warroom",
    )
    if low in ("island", "minimize", "collapse") or any(k in low for k in COLLAPSE_TRIGGERS):
        _append_chat("user", heard, source=source)
        apply_win32_geometry(False)
        push_ui()
        speak_sync("Popping right back into the island." if is_mm else "Back to the island, sir.", priority=True)
        return
    if any(k in low for k in EXPAND_TRIGGERS):
        _append_chat("user", heard, source=source)
        apply_win32_geometry(True)
        push_ui()
        speak_sync("Galaxy war room is wide open for you!" if is_mm else "War room expanded, sir.", priority=True)
        return
    if any(k in low for k in ("shutdown aero", "shut down aero", "kill aero", "terminate aero")):
        _append_chat("user", heard, source=source)
        speak_sync("See y'all next time!" if is_mm else "Powering down, sir.", priority=True)
        hard_kill_aero()

    with _tts_cancel_lock:
        STATE["interrupt"].clear()
        turn_seq = _tts_cancel_seq

    with _ui_lock:
        STATE["route"] = "idle"
        STATE["route_ok"] = False
        STATE["heard_text"] = heard[:120]
        STATE["reply_text"] = ""
        STATE["reply_hold_until"] = time.time() + 6.5
    _append_chat("user", heard, source=source)
    set_agent("AERO", "THINKING", heard)
    add_log("DEVANG", heard)
    set_mode("THINKING", "ANALYZING...", f'You: "{heard}"', f'"{heard[:32]}"')

    stream_buf: list[str] = []
    last_push_t = 0.0

    def _on_stream_tok(tok: str):
        nonlocal last_push_t
        stream_buf.append(tok)
        now_t = time.time()
        if now_t - last_push_t >= 0.08:
            last_push_t = now_t
            with _ui_lock:
                if turn_seq != _tts_cancel_seq:
                    return
                STATE["reply_text"] = "".join(stream_buf)[-220:]
                STATE["reply_hold_until"] = now_t + 6.5
            push_ui()

    try:
        sig_params = inspect.signature(process_directive).parameters
        if "stream_cb" in sig_params and "stop_event" in sig_params:
            reply = process_directive(
                heard, update_agent_cb, collapse_for_action_cb,
                stop_event=STATE["interrupt"], stream_cb=_on_stream_tok,
            )
        elif "stop_event" in sig_params:
            reply = process_directive(heard, update_agent_cb, collapse_for_action_cb, stop_event=STATE["interrupt"])
        else:
            reply = process_directive(heard, update_agent_cb, collapse_for_action_cb)
    except TypeError:
        reply = process_directive(heard, update_agent_cb, collapse_for_action_cb)
    try:
        traces = get_last_turn_traces()
    except Exception:
        traces = []
    STATE["last_traces"] = traces
    used_model = (MODELS.active_model or get_active_model_label()) if hasattr(MODELS, "active_model") else get_active_model_label()
    if STATE.get("route_ok"):
        show_toast("DONE", reply[:68], "DONE", 3.2)

    # Non-blocking async speech in live runtime so consecutive commands ("open X", "now type hello") execute in real time
    if "pytest" not in sys.modules:
        threading.Thread(
            target=speak_sync,
            args=(reply,),
            kwargs={"traces": traces, "model": used_model, "latency_ms": STATE.get("latency_ms", 0), "cancel_seq": turn_seq},
            daemon=True,
            name="aero-speak-async",
        ).start()
        with _ui_lock:
            still_current = (turn_seq == _tts_cancel_seq)
            cur_mode = STATE["mode"]
            is_list = STATE["listening"]
        if still_current and cur_mode in ("THINKING", "ACTING"):
            set_mode("LISTENING" if is_list else "STANDBY")
    else:
        speak_sync(reply, traces=traces, model=used_model, latency_ms=STATE.get("latency_ms", 0), cancel_seq=turn_seq)


# ----------------------------------------------------------------------------
# Transcription + hallucination filtering
# ----------------------------------------------------------------------------
_HALLUCINATIONS = {
    "you", "thank you", "thanks", "thanks for watching", "thank you for watching", "bye", "bye bye",
    "okay", "ok", "um", "uh", "hmm", "mm", "mhm", "so", "the", "i", "oh", "ah", "eh", "huh",
    "subtitles by the amaraorg community", "blank audio", "music", "silence",
}
_SOFT_HALLUCINATIONS = {
    "amen", "good morning", "good night", "good afternoon", "good evening",
    "it's a very good day", "its a very good day", "have a nice day",
    "have a great day", "see you next time", "see you later", "good luck",
    "good job", "i'm sorry", "im sorry", "sorry", "thank you very much",
    "thanks a lot", "please subscribe", "subscribe", "like and subscribe",
    "peace", "god bless", "god bless you", "hallelujah", "hello", "hi",
    "what", "well", "so cool",
}


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9']+", text.lower()))


_ECHO_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "it", "to", "in", "on", "of", "for",
    "and", "sir", "me", "my", "you", "your", "i", "we", "that", "this",
}


_BAD_SCRIPT_RE = re.compile(
    r"[ðþÐÞ\u0400-\u052F\u0600-\u06FF\u0900-\u097F\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF]"
)


def is_hallucination(text: str, segments=None) -> bool:
    if _BAD_SCRIPT_RE.search(str(text or "")):
        return True                                    # non-Latin script / Icelandic Whisper phantom when expecting English
    n = _norm(text)
    if not n:
        return True
    if n in _STOP_WORDS:
        return False
    if n in _HALLUCINATIONS or len(n) <= 1:
        return True
    words = n.split()
    if len(words) >= 4 and len(set(words)) <= max(1, len(words) // 4):   # "aero aero aero aero ..."
        return True
    if len(words) >= 6 and len(set(words)) <= int(len(words) * 0.4):
        return True
    if re.search(r"\b([a-z0-9']+)\b(?:\s+\1\b){3,}", n):               # "No, no. No. No! No, no! No, no!"
        return True
    if segments:
        if all((s.get("no_speech_prob") or 0) > 0.6 and (s.get("avg_logprob") or 0) < -0.8 for s in segments):
            return True
        if all((s.get("avg_logprob") or 0) < -1.0 for s in segments):
            return True
        if n in _SOFT_HALLUCINATIONS and any(
            (s.get("no_speech_prob") or 0) > 0.35 or (s.get("avg_logprob") or 0) < -0.50 for s in segments
        ):
            return True
        if any((s.get("compression_ratio") or 0) > 2.4 for s in segments):
            return True
    with _ui_lock:
        last_txt = LAST_SPOKEN.get("text", "")
        last_end = float(LAST_SPOKEN.get("end", 0.0) or 0.0)
    if last_txt and time.time() - last_end < 10:      # our own TTS leaking into the mic
        spoken_norm = _norm(last_txt)
        sim = difflib.SequenceMatcher(None, n, spoken_norm).ratio()
        if sim > 0.50 or (len(n) > 8 and n in spoken_norm):
            return True
        _echo_q = ("you want me to", "do you want me to", "would you like me to", "shall i", "should i")
        if any(p in n and p in spoken_norm for p in _echo_q):
            return True
        spoken_words = set(spoken_norm.split())
        content_words = [w for w in words if w not in _ECHO_STOPWORDS]
        if spoken_words and content_words:
            overlap = sum(1 for w in content_words if w in spoken_words) / len(content_words)
            if overlap >= 0.70:
                return True
    return False


_http = None
_http_local = threading.local()


def _get_http_session():
    if _http is not None:
        return _http
    sess = getattr(_http_local, "session", None)
    if sess is None:
        import requests
        sess = requests.Session()
        _http_local.session = sess
    return sess


_GEM_STT_COOLDOWN: dict[str, float] = {}


def transcribe(pcm: bytes, rate: int) -> str | None:
    sess = _get_http_session()
    wav = _pcm_to_wav(pcm, rate)
    key = get_groq_key()
    if key:
        tried: set[str] = set()
        first_model = pick_stt_model()
        queue_models = [first_model] if first_model else ["whisper-large-v3-turbo"]
        idx = 0
        fetched_extras = False
        while idx < len(queue_models):
            model = queue_models[idx]
            idx += 1
            if not model or model in tried or "distil-whisper" in model.lower():
                continue
            tried.add(model)
            try:
                r = sess.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {key}"},
                    files={"file": ("speech.wav", wav, "audio/wav")},
                    # Deliberately NO "prompt": priming Whisper with names made it echo them on silence.
                    data={"model": model, "language": "en", "temperature": "0",
                          "response_format": "verbose_json"},
                    timeout=10)
                if r.status_code == 200:
                    try:
                        report_stt_result(model, 200)
                    except Exception:
                        pass
                    j = r.json()
                    txt = (j.get("text") or "").strip()
                    if is_hallucination(txt, j.get("segments")):
                        log_comms("STT_DROP", repr(txt))
                        return None
                    return txt
                hdrs = getattr(r, "headers", None) or {}
                try:
                    retry_after = float(hdrs.get("retry-after", 30.0) or 30.0)
                except Exception:
                    retry_after = 30.0
                if r.status_code in (429, 404, 403) or r.status_code >= 500:
                    try:
                        report_stt_result(model, r.status_code, retry_after)
                    except Exception:
                        pass
                log_comms("STT_WARN", f"{model} HTTP {r.status_code}: {r.text[:100]}")
            except Exception as e:
                log_comms("STT_ERR", f"{model}: {e}")
            if not fetched_extras:
                fetched_extras = True
                try:
                    for cm in stt_candidates(key):
                        if cm and cm not in tried and cm not in queue_models and "distil-whisper" not in cm.lower():
                            queue_models.append(cm)
                except Exception:
                    pass
                for fb in ("whisper-large-v3-turbo", "whisper-large-v3"):
                    if fb not in tried and fb not in queue_models:
                        queue_models.append(fb)
    gem_key = ""
    try:
        gem_key = get_gemini_key()
    except Exception:
        gem_key = ""
    if gem_key:
        b64_wav = base64.b64encode(wav).decode("ascii")
        gem_payload = {
            "contents": [{
                "role": "user",
                "parts": [
                    {"text": "Transcribe the spoken English audio verbatim. Output only the spoken words, or an empty string if silent."},
                    {"inlineData": {"mimeType": "audio/wav", "data": b64_wav}},
                ],
            }],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 256},
        }
        now_m = time.monotonic()
        for g_model in ("gemini-3.5-transcribe", "gemini-flash-latest"):
            if _GEM_STT_COOLDOWN.get(g_model, 0.0) > now_m:
                continue
            try:
                r = sess.post(
                    f"{GEMINI_BASE}/models/{g_model}:generateContent",
                    headers={"x-goog-api-key": gem_key, "Content-Type": "application/json"},
                    json=gem_payload,
                    timeout=8,
                )
                if r.status_code == 200:
                    j_gem = r.json() if hasattr(r, "json") else {}
                    cands = j_gem.get("candidates") or []
                    content_obj = (cands[0].get("content") if cands and isinstance(cands[0], dict) else None) or {}
                    parts = content_obj.get("parts") or []
                    if not parts:
                        _GEM_STT_COOLDOWN[g_model] = now_m + 45.0
                        continue
                    txt = " ".join(
                        p.get("text", "") for p in parts
                        if isinstance(p, dict) and not p.get("thought")
                    ).strip()
                    if txt:
                        return None if is_hallucination(txt) else txt
                    return None
                if r.status_code in (400, 403, 404, 429):
                    _GEM_STT_COOLDOWN[g_model] = now_m + (300.0 if r.status_code in (404, 400) else 60.0)
                log_comms("STT_WARN", f"{g_model} HTTP {r.status_code}: {r.text[:100]}")
            except Exception as e:
                _GEM_STT_COOLDOWN[g_model] = now_m + 45.0
                log_comms("STT_ERR", f"{g_model}: {e}")
    # Offline cached faster-whisper fallback (avoids failing on Groq 429 rate limits)
    try:
        txt_local = _transcribe_local_whisper(pcm, rate)
        if txt_local:
            return txt_local
    except Exception:
        pass
    try:                                    # online web-speech fallback
        import speech_recognition as sr
        txt = sr.Recognizer().recognize_google(sr.AudioData(pcm, rate, 2), language="en-IN").strip()
        return None if is_hallucination(txt) else txt
    except Exception:
        return None


_LOCAL_WHISPER_LOCK = threading.Lock()
_LOCAL_WHISPER_MODEL = None
_LOCAL_WHISPER_FAILED = False


def _transcribe_local_whisper(pcm: bytes, rate: int) -> str | None:
    global _LOCAL_WHISPER_MODEL, _LOCAL_WHISPER_FAILED
    if _LOCAL_WHISPER_FAILED or not pcm or len(pcm) < 3200:
        return None
    if frame_rms(pcm) < 140.0:
        return None
    with _LOCAL_WHISPER_LOCK:
        if _LOCAL_WHISPER_MODEL is None and not _LOCAL_WHISPER_FAILED:
            try:
                from faster_whisper import WhisperModel
                _LOCAL_WHISPER_MODEL = WhisperModel("base", device="cpu", compute_type="int8", local_files_only=True)
            except Exception:
                _LOCAL_WHISPER_FAILED = True
                return None
        model = _LOCAL_WHISPER_MODEL
    if model is None:
        return None
    import numpy as _np
    audio_f32 = _np.frombuffer(pcm, dtype=_np.int16).astype(_np.float32) / 32768.0
    if rate != 16000 and audio_f32.size > 1:
        n_out = max(1, int(round(audio_f32.size * 16000.0 / float(rate))))
        audio_f32 = _np.interp(
            _np.linspace(0.0, 1.0, num=n_out, endpoint=False),
            _np.linspace(0.0, 1.0, num=audio_f32.size, endpoint=False),
            audio_f32,
        ).astype(_np.float32)
    segs_iter, _info = model.transcribe(
        audio_f32, language="en", beam_size=1, vad_filter=True, condition_on_previous_text=False
    )
    segs = list(segs_iter)
    if not segs:
        return None
    seg_dicts = [
        {
            "no_speech_prob": float(getattr(s, "no_speech_prob", 0.0) or 0.0),
            "avg_logprob": float(getattr(s, "avg_logprob", 0.0) or 0.0),
            "compression_ratio": float(getattr(s, "compression_ratio", 0.0) or 0.0),
        }
        for s in segs
    ]
    txt = " ".join(getattr(s, "text", "") for s in segs).strip()
    if not txt or is_hallucination(txt, seg_dicts):
        if txt:
            log_comms("STT_DROP", repr(txt))
        return None
    return txt


def _pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def find_wake(text: str):
    """Return (matched, remainder_text). Token based, so 'arrow' in a sentence doesn't wake Aero."""
    toks = list(re.finditer(r"[A-Za-z']+", text))
    for i, m in enumerate(toks[:12]):
        w = m.group(0).lower().strip("'")
        prev = toks[i - 1].group(0).lower() if i else ""
        if w in STRONG_WAKE or (w in WEAK_WAKE and prev in WAKE_PREFIX):
            return True, text[m.end():].strip(" ,.!?-:")
    return False, ""


_HOLD_TRAILING = {
    "and", "or", "to", "for", "with", "in", "on", "about", "then",
    "from", "into", "the", "a", "an", "my", "of", "at",
}
_held_lock = threading.Lock()
_HELD_UTT: dict = {"text": "", "timer": None}


def should_hold_partial(text: str) -> bool:
    """Return True if a short live utterance clearly trails off on a connector word."""
    words = _norm(text).split()
    return 1 <= len(words) <= 5 and words[-1] in _HOLD_TRAILING


def _flush_held_utterance():
    with _held_lock:
        txt = _HELD_UTT["text"]
        _HELD_UTT["text"] = ""
        _HELD_UTT["timer"] = None
    if txt:
        submit_utterance(("voice_text", txt))


def _process_heard_text(heard: str, source: str = "voice"):
    if not heard:
        return
    if STATE["listening"]:
        if heard.lower().strip(" .,!?") in _STOP_WORDS:
            with _ui_lock:
                STATE["heard_text"] = ""
            with _held_lock:
                if _HELD_UTT["timer"]:
                    _HELD_UTT["timer"].cancel()
                _HELD_UTT["text"] = ""
                _HELD_UTT["timer"] = None
            execute_turn(heard, source=source)
            return
        with _held_lock:
            prev = _HELD_UTT["text"]
            if _HELD_UTT["timer"]:
                _HELD_UTT["timer"].cancel()
                _HELD_UTT["timer"] = None
            combined = f"{prev} {heard}".strip() if prev else heard
            if not prev and should_hold_partial(combined):
                _HELD_UTT["text"] = combined
                t = threading.Timer(0.55, _flush_held_utterance)
                t.daemon = True
                t.start()
                _HELD_UTT["timer"] = t
                with _ui_lock:
                    STATE["heard_text"] = ""
                    STATE["pill_text"] = f'"{combined}..."'
                push_ui()
                return
            _HELD_UTT["text"] = ""
        with _ui_lock:
            STATE["heard_text"] = combined[:120]
        execute_turn(combined, source=source)
        return
    ok, rest = find_wake(heard)
    if not ok:
        return                                         # standby: ignore everything but the wake word
    log_comms("WAKE_WORD", heard)
    switch_to_live_listen()
    rest_norm = _norm(rest)
    if len(rest.split()) >= 2 or (len(rest_norm) >= 3 and rest_norm not in _HALLUCINATIONS):
        execute_turn(rest, source=source)


def handle_audio(pcm: bytes, rate: int):
    dur = len(pcm) / 2 / rate
    if not STATE["listening"] and dur > 9:
        return
    t0 = time.time()
    heard = transcribe(pcm, rate)
    if not heard:
        return
    log_comms("STT", f"{heard} ({int((time.time() - t0) * 1000)}ms, {dur:.1f}s audio)")
    _process_heard_text(heard, source="voice")


def worker_loop():
    with com_thread_scope():
        while True:
            kind, payload = UTT_Q.get()
            try:
                if kind in ("text", "typed"):
                    execute_turn(str(payload), source="text")
                elif kind == "voice_text":
                    early_txt = str(payload).strip()
                    if early_txt and not is_hallucination(early_txt):
                        _process_heard_text(early_txt, source="voice")
                else:
                    pcm, rate = payload
                    handle_audio(pcm, rate)
            except Exception as e:
                log_comms("TURN_ERR", f"{type(e).__name__}: {e}")
                add_log("ERROR", str(e)[:90])
                if STATE["mode"] in ("THINKING", "ACTING", "SPEAKING"):
                    set_mode("LISTENING" if STATE["listening"] else "STANDBY")


def submit_utterance(item):
    try:
        UTT_Q.put_nowait(item)
    except queue.Full:
        try:
            UTT_Q.get_nowait()
        except queue.Empty:
            pass
        try:
            UTT_Q.put_nowait(item)
        except queue.Full:
            pass


# ----------------------------------------------------------------------------
# Streaming voice engine: VAD + pre-roll + barge-in
# ----------------------------------------------------------------------------
def frame_rms(buf: bytes) -> float:
    a = array.array("h")
    a.frombytes(buf)
    return math.sqrt(sum(x * x for x in a) / len(a)) if a else 0.0


def _condition_pcm(raw_pcm: bytes) -> bytes | None:
    """Remove DC offset, drop ultra-quiet murmurs, and apply percentile-safe AGC (-4 dBFS target)."""
    if not raw_pcm:
        return None
    samples = array.array("h")
    samples.frombytes(raw_pcm)
    n = len(samples)
    if not n:
        return None
    mean = sum(samples) / n
    centered = [x - mean for x in samples]
    abs_vals = [abs(x) for x in centered]
    peak = max(abs_vals)
    rms = math.sqrt(sum(x * x for x in centered) / n)
    if peak < 700 or rms < 160:
        return None
    # Reject isolated electrical click/crackle spikes (high crest factor with weak RMS energy)
    if rms < 260 and (peak / max(rms, 1.0)) > 15.0:
        return None
    # Use 98th percentile envelope so a single transient click doesn't starve soft voice gain
    sorted_abs = sorted(abs_vals)
    p98 = sorted_abs[min(n - 1, int(n * 0.98))]
    ref_amp = max(float(p98), float(rms) * 1.4, 1.0)
    gain = 1.0
    if 450 <= peak and ref_amp < 18500:
        gain = min(8.0, 18500.0 / ref_amp)
    if gain > 1.15:
        out = array.array("h", (max(-32767, min(32767, int(round(x * gain)))) for x in centered))
    elif abs(mean) >= 4.0:
        out = array.array("h", (max(-32767, min(32767, int(round(x)))) for x in centered))
    else:
        return raw_pcm
    return out.tobytes()


_BAD_MIC_COOLDOWN: dict[int, float] = {}


def _to_16k_mono_pcm(raw: bytes, src_rate: int, src_ch: int) -> bytes:
    """Downmix multi-channel native audio and resample cleanly to 16 kHz mono int16 PCM."""
    if not raw or (src_rate == VoiceEngine.RATE and src_ch == 1):
        return raw
    import numpy as _np
    arr = _np.frombuffer(raw, dtype=_np.int16).astype(_np.float32)
    if src_ch > 1:
        trim = (arr.size // src_ch) * src_ch
        if trim <= 0:
            return b""
        arr = arr[:trim].reshape(-1, src_ch).mean(axis=1)
    if src_rate != VoiceEngine.RATE and arr.size > 1:
        n_out = max(1, int(round(arr.size * float(VoiceEngine.RATE) / float(src_rate))))
        arr = _np.interp(
            _np.linspace(0.0, 1.0, num=n_out, endpoint=False),
            _np.linspace(0.0, 1.0, num=arr.size, endpoint=False),
            arr,
        )
    return _np.clip(arr, -32767.0, 32767.0).astype(_np.int16).tobytes()


def list_input_devices(pa=None, force: bool = False) -> list[dict]:
    """Enumerate available PyAudio input devices with native/16k probing and smart scoring."""
    if pa is None and not force:
        with _MIC_CACHE_LOCK:
            if _MIC_CACHE["devs"] and (time.time() - _MIC_CACHE["ts"]) < 4.0:
                return [dict(d) for d in _MIC_CACHE["devs"]]
    own_pa = False
    if pa is None:
        try:
            import pyaudio
            pa = pyaudio.PyAudio()
            own_pa = True
        except Exception:
            return []
    import pyaudio as _pyaudio
    out: list[dict] = []
    try:
        try:
            def_idx = int(pa.get_default_input_device_info()["index"])
        except Exception:
            def_idx = -1
        for i in range(pa.get_device_count()):
            try:
                d = pa.get_device_info_by_index(i)
            except Exception:
                continue
            ch = int(d.get("maxInputChannels", 0) or 0)
            if ch <= 0:
                continue
            name = str(d.get("name", "") or "")
            try:
                ha = str(pa.get_host_api_info_by_index(d["hostApi"])["name"])
            except Exception:
                ha = ""
            low = name.lower()
            hal = ha.lower()
            nat_sr = int(round(float(d.get("defaultSampleRate", 48000.0) or 48000.0)))
            skip_probe = (
                "wdm-ks" in hal
                or any(k in low for k in ("sound mapper", "primary sound", "stereo mix", "pc speaker", "loopback", "what u hear", "wave out"))
            )
            ok_16k = False
            native_ok = False
            cap_rate = 16000
            cap_ch = 1
            if not skip_probe:
                # Probe native rate + channels first for WASAPI / Smart Sound arrays (16k/1ch often yields flat zeroes on SST)
                probe_list = []
                if "wasapi" in hal or ch >= 2:
                    probe_list.append((nat_sr, min(max(1, ch), 2)))
                    if ch > 2 and "mme" in hal:
                        probe_list.append((nat_sr, min(ch, 4)))
                    probe_list.append((nat_sr, 1))
                probe_list.append((16000, 1))
                for sr_try, ch_try in probe_list:
                    try:
                        if pa.is_format_supported(sr_try, input_device=i, input_channels=ch_try, input_format=_pyaudio.paInt16):
                            if sr_try == 16000 and ch_try == 1:
                                ok_16k = True
                            else:
                                native_ok = True
                            if cap_rate == 16000 and cap_ch == 1 and not ok_16k:
                                cap_rate, cap_ch = sr_try, ch_try
                            elif native_ok and (sr_try > 16000 or ch_try > 1):
                                cap_rate, cap_ch = sr_try, ch_try
                            break
                    except Exception:
                        continue
                if not ok_16k:
                    try:
                        ok_16k = bool(pa.is_format_supported(
                            VoiceEngine.RATE, input_device=i, input_channels=1, input_format=_pyaudio.paInt16
                        ))
                    except Exception:
                        ok_16k = False

            usable = ok_16k or native_ok
            score = 0
            if any(k in low for k in ("sound mapper", "primary sound", "stereo mix", "pc speaker", "loopback", "what u hear", "wave out")):
                score -= 300
            if "wdm-ks" in hal:
                score -= 150
            elif "wasapi" in hal:
                score += 45
            elif "mme" in hal:
                score += 28
            elif "directsound" in hal:
                score -= 95
            if any(k in low for k in ("hands-free", "bthhfenum", "ag audio", "headset", "bluetooth", "airpods", "buds")):
                score -= 60
            elif any(k in low for k in ("microphone array", "smart sound", "intel", "realtek", "conexant", "yeti", "shure", "rode", "elgato", "usb", "webcam", "microphone")):
                score += 120
            if ch >= 2:
                score += 15
            if i == def_idx:
                score += 3
            if not usable:
                score -= 500
            out.append({
                "index": i,
                "name": name,
                "host_api": ha,
                "channels": ch,
                "rate": float(d.get("defaultSampleRate", 0.0) or 0.0),
                "capture_rate": cap_rate,
                "capture_ch": cap_ch,
                "is_default": (i == def_idx),
                "supported_16k": usable,
                "score": score,
            })
        if own_pa:
            with _MIC_CACHE_LOCK:
                _MIC_CACHE["devs"] = [dict(d) for d in out]
                _MIC_CACHE["ts"] = time.time()
    finally:
        if own_pa and pa is not None:
            try:
                pa.terminate()
            except Exception:
                pass
    return out


def _select_input_device(pa) -> tuple[int | None, dict | None]:
    """Select the highest-quality usable input mic, preferring native WASAPI/MME arrays over DirectSound/BT SCO."""
    devs = list_input_devices(pa)
    if not devs:
        return None, None
    by_idx = {d["index"]: d for d in devs}
    pref = STATE.get("mic_index")
    if pref is None:
        env_idx = os.environ.get("AERO_MIC_INDEX", "").strip()
        if env_idx:
            try:
                pref = int(env_idx)
            except Exception:
                pref = None
    if isinstance(pref, int) and pref in by_idx and by_idx[pref]["supported_16k"]:
        return pref, by_idx[pref]
    now = time.monotonic()
    supported = [d for d in devs if d["supported_16k"] and _BAD_MIC_COOLDOWN.get(d["index"], 0.0) < now]
    if not supported:
        supported = [d for d in devs if d["supported_16k"]]
    if not supported:
        return None, None
    best = max(supported, key=lambda d: (d["score"], d["channels"], -d["index"]))
    return best["index"], best


def _has_preferred_alt_mic(exclude_idx: int) -> bool:
    """Return True if another healthy non-DirectSound/non-Bluetooth input mic is available."""
    now = time.monotonic()
    for d in list_input_devices():
        if d.get("index") == exclude_idx or not d.get("supported_16k"):
            continue
        if _BAD_MIC_COOLDOWN.get(d["index"], 0.0) >= now:
            continue
        if int(d.get("score", 0) or 0) >= 80:
            return True
    return False


class VoiceEngine:
    RATE = 16000
    FRAME = 480                 # 30 ms
    PREROLL = 15                # 450 ms kept before speech onset
    START_FRAMES = 4            # 120 ms of voice starts an utterance
    BARGE_FRAMES = 9            # 270 ms of loud voice over TTS = barge-in
    END_SILENCE = 13            # 390 ms of silence ends it (snappy Freefall-like cadence)
    MIN_VOICED = 10             # < 300 ms of voice is a click/cough, discarded
    MAX_FRAMES = 500            # 15 s hard cap
    MIN_ABS, FLOOR_K = 480.0, 3.1
    SPEAK_ABS, SPEAK_K = 2200.0, 6.0

    def __init__(self, on_utterance, is_speaking, on_barge_in, on_level, early_transcribe_fn=None):
        self.on_utterance, self.is_speaking = on_utterance, is_speaking
        self.on_barge_in, self.on_level = on_barge_in, on_level
        self.early_transcribe_fn = early_transcribe_fn
        self.mute_until = 0.0
        self._stop = threading.Event()
        self._reopen = threading.Event()
        self.floor = 300.0

    def stop(self):
        self._stop.set()

    def request_reopen(self):
        self._reopen.set()

    def run(self):
        while not self._stop.is_set():
            pa = stream = None
            reopen_req = False
            dev_idx = None
            try:
                import pyaudio
                self._reopen.clear()
                pa = pyaudio.PyAudio()
                dev_idx, dev_info = _select_input_device(pa)
                cap_rate = int((dev_info or {}).get("capture_rate") or self.RATE)
                cap_ch = int((dev_info or {}).get("capture_ch") or 1)
                cap_chunk = max(self.FRAME, int(round(cap_rate * 0.03)))
                stream_rate, stream_ch = cap_rate, cap_ch
                open_attempts = []
                if dev_idx is not None:
                    open_attempts.append((dev_idx, cap_rate, cap_ch))
                    if (cap_rate, cap_ch) != (self.RATE, 1):
                        open_attempts.append((dev_idx, self.RATE, 1))
                open_attempts.append((None, self.RATE, 1))
                last_open_err = None
                for cand_idx, cand_sr, cand_ch in open_attempts:
                    try:
                        cand_chunk = max(self.FRAME, int(round(cand_sr * 0.03)))
                        kw = dict(format=pyaudio.paInt16, channels=cand_ch, rate=cand_sr,
                                  input=True, frames_per_buffer=cand_chunk)
                        if cand_idx is not None:
                            kw["input_device_index"] = cand_idx
                        stream = pa.open(**kw)
                        dev_idx, stream_rate, stream_ch = cand_idx, cand_sr, cand_ch
                        if cand_idx is None:
                            dev_info = None
                        break
                    except Exception as oe:
                        last_open_err = oe
                if stream is None:
                    if STATE.get("mic_index") == dev_idx:
                        STATE["mic_index"] = None
                    raise last_open_err or RuntimeError("Could not open input stream")
                dev_name = (dev_info or {}).get("name") or "System Default Mic"
                host_api = (dev_info or {}).get("host_api") or "Default"
                STATE["mic_ok"] = True
                STATE["mic_device"] = dev_name
                log_comms("MIC", f"Bound [{dev_idx if dev_idx is not None else 'default'}] {dev_name} ({host_api}, {stream_rate}Hz/{stream_ch}ch -> 16kHz/1ch)")
                add_log("MIC", f"Mic: {dev_name[:42]}")
                self._loop(stream, stream_rate=stream_rate, stream_ch=stream_ch, dev_idx=dev_idx, dev_info=dev_info)
                reopen_req = self._reopen.is_set()
            except Exception as e:
                STATE["mic_ok"] = False
                log_comms("MIC_ERR", f"{type(e).__name__}: {e}")
                add_log("MIC", "Microphone unavailable, retrying...")
                time.sleep(2.5)
            finally:
                try:
                    if stream:
                        stream.stop_stream()
                        stream.close()
                    if pa:
                        pa.terminate()
                except Exception:
                    pass
                if reopen_req and not self._stop.is_set():
                    time.sleep(0.15)

    def _loop(self, stream, stream_rate: int | None = None, stream_ch: int = 1, dev_idx: int | None = None, dev_info: dict | None = None):
        pre = deque(maxlen=self.PREROLL)
        frames: list[bytes] = []
        in_speech, starts, voiced, silence, n = False, 0, 0, 0, 0
        dead_frames = 0
        seen_audio = False
        last_early_t = 0.0
        voiced_rms_acc = 0.0
        sr_read = int(stream_rate or self.RATE)
        ch_read = max(1, int(stream_ch or 1))
        chunk_read = self.FRAME if sr_read == self.RATE else max(self.FRAME, int(round(sr_read * 0.03)))
        dev_score = int((dev_info or {}).get("score", 100) or 100)
        self.floor = 300.0
        early = (
            freefall_rt.EarlyTranscriber(
                self.early_transcribe_fn,
                rate=self.RATE,
                pause_ms=240,
                condition_fn=_condition_pcm,
            )
            if callable(self.early_transcribe_fn)
            else None
        )
        while not self._stop.is_set() and not self._reopen.is_set():
            raw = stream.read(chunk_read, exception_on_overflow=False)
            data = _to_16k_mono_pcm(raw, sr_read, ch_read) if (sr_read != self.RATE or ch_read != 1) else raw
            n += 1
            # Discard initial driver/buffer pops on real audio streams so floor/STT stays clean
            if stream_rate is not None and n <= 8:
                continue
            rms = frame_rms(data)
            self.on_level(rms)
            speaking = self.is_speaking()
            muted = time.time() < self.mute_until
            if rms >= 25.0:
                seen_audio = True
                dead_frames = 0
            elif (
                stream_rate is not None
                and dev_idx is not None
                and STATE.get("mic_index") is None
                and not seen_audio
                and not speaking
                and not muted
            ):
                # Never ban a working Intel SST WASAPI/MME mic just for going silent between user utterances
                dead_frames += 1
                if dead_frames >= 1200 and (dev_score < 80 or _has_preferred_alt_mic(dev_idx)):
                    _BAD_MIC_COOLDOWN[dev_idx] = time.monotonic() + 25.0
                    log_comms("MIC_WARN", f"Device [{dev_idx}] yielded flat startup silence; switching microphone.")
                    self.request_reopen()
                    return
            thr = max(self.SPEAK_ABS, self.floor * self.SPEAK_K) if speaking else max(self.MIN_ABS, self.floor * self.FLOOR_K)
            loud = rms > thr and not muted

            if not in_speech:
                pre.append(data)
                if not loud:
                    starts = 0
                    if not speaking and not muted:
                        self.floor = min(2500.0, max(80.0, 0.97 * self.floor + 0.03 * rms))
                    continue
                starts += 1
                if n > 20 and starts >= (self.BARGE_FRAMES if speaking else self.START_FRAMES):
                    in_speech, voiced, silence = True, starts, 0
                    voiced_rms_acc = rms
                    frames = list(pre)[-(8 if speaking else self.PREROLL):]
                    if early is not None:
                        early.reset()
                    if speaking:
                        self.on_barge_in()
            else:
                frames.append(data)
                if loud:
                    voiced += 1
                    silence = 0
                    voiced_rms_acc += rms
                else:
                    silence += 1
                now_m = time.monotonic()
                if (
                    early is not None
                    and STATE.get("listening")
                    and voiced >= 7
                    and (now_m - last_early_t >= 2.5 or early._heard)
                    and not stt_rate_limited()
                ):
                    prev_sc = early.started_count
                    early.feed(data, loud=loud, get_audio_so_far=lambda f=frames: b"".join(f))
                    if early.started_count > prev_sc:
                        last_early_t = now_m
                if silence >= self.END_SILENCE or len(frames) >= self.MAX_FRAMES:
                    if len(frames) >= self.MAX_FRAMES and voiced >= int(self.MAX_FRAMES * 0.85):
                        # Steady static/hum pinned VAD open for 15s -> raise noise floor so it recovers cleanly
                        avg_v_rms = voiced_rms_acc / max(1, voiced)
                        self.floor = min(2500.0, max(self.floor, avg_v_rms * 0.82))
                    keep = frames[:len(frames) - max(0, silence - 7)]      # trim silent tail, keep 210 ms
                    if voiced >= self.MIN_VOICED:
                        # Zero-wait check so PyAudio capture thread never stalls for speculative STT
                        early_txt = early.take(wait_s=0.0) if (early is not None and STATE.get("listening")) else None
                        if early_txt:
                            log_comms("EARLY_STT", early_txt)
                            submit_utterance(("voice_text", early_txt))
                        else:
                            conditioned = _condition_pcm(b"".join(keep))
                            if conditioned:
                                self.on_utterance((conditioned, self.RATE))
                    if early is not None:
                        early.reset()
                    in_speech, starts, voiced, silence = False, 0, 0, 0
                    voiced_rms_acc = 0.0
                    frames = []
                    pre.clear()


def _on_level(rms: float):
    STATE["level"] = min(1.0, (rms / 5000.0) ** 0.6)


def _on_barge_in():
    _interrupt_tts()
    add_log("VOICE", "Barge-in detected.")


_last_type_focus = 0.0


def focus_quick_type():
    """Alt+T: bring Aero to front and focus the quick-type bar (hover input or War Room composer)."""
    global _last_type_focus
    now = time.time()
    if now - _last_type_focus < 0.25:
        return
    _last_type_focus = now
    win = STATE.get("win")
    if STATE.get("expanded"):
        hwnd = find_process_hwnd()
        _bring_window_to_front(hwnd)
        if win:
            try:
                win.evaluate_js("window.__aeroFocusInput&&window.__aeroFocusInput('war');")
            except Exception:
                pass
        return
    if STATE.get("ghost"):
        with _toggle_lock:
            STATE["ghost"] = False
    apply_win32_geometry(expand=False, hover=True, animate=True)
    hwnd = find_process_hwnd()
    _bring_window_to_front(hwnd)
    if win:
        try:
            win.evaluate_js("window.__aeroFocusInput&&window.__aeroFocusInput('hover');")
        except Exception:
            pass


# ----------------------------------------------------------------------------
# Hotkeys: RegisterHotKey (instant, consumed) with GetAsyncKeyState fallback
# ----------------------------------------------------------------------------
def hotkey_thread():
    u = ctypes.windll.user32
    # Layer 1: keyboard library hook (WH_KEYBOARD_LL)
    try:
        import keyboard
        for hk in ("alt+a", "alt+space", "shift+alt+space"):
            keyboard.add_hotkey(hk, switch_to_live_listen)
        keyboard.add_hotkey("alt+t", focus_quick_type)
        keyboard.add_hotkey("alt+s", switch_to_standby)
        keyboard.add_hotkey("alt+g", lambda: set_ghost_mode(None))
        keyboard.add_hotkey("alt+q", hard_kill_aero)
    except Exception:
        pass

    # Layer 2: Polling loop in background unconditionally
    threading.Thread(target=poll_hotkeys, daemon=True).start()

    # Layer 3: RegisterHotKey with Windows message queue
    MOD_ALT, MOD_NOREPEAT, WM_HOTKEY = 0x1, 0x4000, 0x0312
    acts = {
        1: (0x41, switch_to_live_listen),
        2: (0x53, switch_to_standby),
        3: (0x51, hard_kill_aero),
        4: (0x47, lambda: set_ghost_mode(None)),
        5: (0x54, focus_quick_type),
    }
    for i, (vk, _) in acts.items():
        try:
            u.RegisterHotKey(None, i, MOD_ALT | MOD_NOREPEAT, vk)
        except Exception:
            pass
    msg = wintypes.MSG()
    while u.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
        if msg.message == WM_HOTKEY and msg.wParam in acts:
            fn = acts[msg.wParam][1]
            if fn is hard_kill_aero:
                fn()
            else:
                threading.Thread(target=fn, daemon=True).start()


def poll_hotkeys():
    u = ctypes.windll.user32
    down = lambda vk: bool(u.GetAsyncKeyState(vk) & 0x8000)
    prev = {"a": False, "s": False, "g": False, "t": False}
    while True:
        try:
            # Check VK_MENU, VK_LMENU, VK_RMENU
            alt_down = down(0x12) or down(0xA4) or down(0xA5)
            if alt_down:
                if down(0x51):  # Alt+Q
                    hard_kill_aero()
                for name, vk, fn in (
                    ("a", 0x41, switch_to_live_listen),
                    ("s", 0x53, switch_to_standby),
                    ("g", 0x47, lambda: set_ghost_mode(None)),
                    ("t", 0x54, focus_quick_type),
                ):
                    cur = down(vk)
                    if cur and not prev[name]:
                        threading.Thread(target=fn, daemon=True).start()
                    prev[name] = cur
            else:
                prev["a"] = prev["s"] = prev["g"] = prev["t"] = False
        except Exception:
            pass
        time.sleep(0.02)


# ----------------------------------------------------------------------------
# Live Windows 11 Media Transport Controls (SMTC) Loop
# ----------------------------------------------------------------------------
_WARM_MEDIA_PALETTES = (
    ("#f59e0b", "#fb7185"),
    ("#fb923c", "#facc15"),
    ("#f43f5e", "#a78bfa"),
    ("#818cf8", "#f472b6"),
    ("#ec4899", "#f59e0b"),
)


def _warm_fallback_colors(title: str, artist: str) -> tuple[str, str]:
    seed = sum(ord(ch) for ch in f"{title}|{artist}") % len(_WARM_MEDIA_PALETTES)
    return _WARM_MEDIA_PALETTES[seed]


def _hls_to_hex(h: float, l: float, s: float) -> str:
    r, g, b = colorsys.hls_to_rgb(h % 1.0, max(0.0, min(1.0, l)), max(0.0, min(1.0, s)))
    return f"#{int(round(r * 255)):02x}{int(round(g * 255)):02x}{int(round(b * 255)):02x}"


def _extract_art_and_palette(raw_bytes: bytes, title: str, artist: str) -> tuple[str, str, str]:
    """Resize album art to 64x64 JPEG data URI and extract two harmonious vibrant hex colors."""
    c1, c2 = _warm_fallback_colors(title, artist)
    if not raw_bytes:
        return "", c1, c2
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(raw_bytes)) as src:
            rgb_im = src.convert("RGB")
            thumb = ImageOps.fit(rgb_im, (64, 64), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            thumb.save(buf, format="JPEG", quality=86, optimize=True)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            data_uri = f"data:image/jpeg;base64,{b64}"

            sample = thumb.resize((24, 24), Image.Resampling.BILINEAR)
            bins: list[list] = [[0.0, 0.0, 0.0, 0.0] for _ in range(12)]
            pixels = sample.get_flattened_data() if hasattr(sample, "get_flattened_data") else sample.getdata()
            for r, g, b in pixels:
                rf, gf, bf = r / 255.0, g / 255.0, b / 255.0
                h, s, v = colorsys.rgb_to_hsv(rf, gf, bf)
                if v < 0.16 or s < 0.16 or (s < 0.20 and v > 0.88):
                    continue
                w = (s ** 1.2) * (0.45 + 0.55 * v)
                bi = int(h * 12) % 12
                bins[bi][0] += w
                bins[bi][1] += rf * w
                bins[bi][2] += gf * w
                bins[bi][3] += bf * w

            ranked = sorted(range(12), key=lambda i: bins[i][0], reverse=True)
            if bins[ranked[0]][0] > 0:
                b1 = ranked[0]
                w1 = bins[b1][0]
                h1, l1, s1 = colorsys.rgb_to_hls(bins[b1][1] / w1, bins[b1][2] / w1, bins[b1][3] / w1)
                c1 = _hls_to_hex(h1, min(0.68, max(0.52, l1)), min(0.88, max(0.58, s1)))
                b2 = None
                for cand in ranked[1:]:
                    if bins[cand][0] <= 0:
                        break
                    dist = min((cand - b1) % 12, (b1 - cand) % 12)
                    if dist >= 2:
                        b2 = cand
                        break
                if b2 is None and bins[ranked[1]][0] > bins[ranked[0]][0] * 0.18:
                    b2 = ranked[1]
                if b2 is not None:
                    w2 = bins[b2][0]
                    h2, l2, s2 = colorsys.rgb_to_hls(bins[b2][1] / w2, bins[b2][2] / w2, bins[b2][3] / w2)
                    c2 = _hls_to_hex(h2, min(0.74, max(0.58, l2)), min(0.86, max(0.55, s2)))
                else:
                    c2 = _hls_to_hex(h1 + 0.09, min(0.74, max(0.58, l1 + 0.08)), min(0.86, max(0.55, s1)))
            return data_uri, c1, c2
    except Exception:
        return "", c1, c2


async def _read_thumbnail_bytes(thumb_ref) -> bytes:
    """Read WinRT SMTC thumbnail bytes in a chunked Buffer loop with strict timeouts (STA-safe)."""
    if not thumb_ref:
        return b""
    stream = None
    try:
        import winsdk.windows.storage.streams as ws
        stream = await asyncio.wait_for(thumb_ref.open_read_async(), timeout=1.5)
        if not stream:
            return b""
        sz = int(getattr(stream, "size", 0) or 0)
        target_cap = min(sz if sz > 0 else 512 * 1024, 4 * 1024 * 1024)
        chunks: list[bytes] = []
        total = 0
        while total < target_cap:
            want = min(65536, target_cap - total)
            buf = ws.Buffer(want)
            out_buf = await asyncio.wait_for(
                stream.read_async(buf, want, ws.InputStreamOptions.READ_AHEAD),
                timeout=1.5,
            )
            n = int(getattr(out_buf, "length", 0) or 0)
            if n <= 0:
                break
            dr = ws.DataReader.from_buffer(out_buf)
            try:
                raw = bytearray(n)
                dr.read_bytes(raw)
                chunks.append(bytes(raw))
                total += n
            finally:
                try:
                    dr.close()
                except Exception:
                    pass
            if sz > 0 and total >= sz:
                break
        return b"".join(chunks)
    except Exception:
        return b""
    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


async def _pick_best_smtc_session(mgr):
    """Inspect current + all SMTC sessions and prefer an actively playing session over a stale paused one."""
    cur = mgr.get_current_session()
    sessions = list(mgr.get_sessions() or [])
    candidates = []
    if cur is not None:
        candidates.append((cur, True))
    for s in sessions:
        candidates.append((s, False))

    best = None
    best_score = -1
    seen_keys: set[tuple[str, str, int]] = set()
    for s, is_cur in candidates:
        try:
            info = s.get_playback_info()
            status_num = int(getattr(info, "playback_status", 0) or 0)
            props = await asyncio.wait_for(s.try_get_media_properties_async(), timeout=1.2)
            title = (getattr(props, "title", "") or "").strip() if props else ""
            artist = (getattr(props, "artist", "") or "").strip() if props else ""
            app_id = str(getattr(s, "source_app_user_model_id", "") or "")
            sig = (app_id, title, status_num)
            if not is_cur and sig in seen_keys:
                continue
            seen_keys.add(sig)
            if status_num == 4 and title:
                score = 40 + (2 if is_cur else 0)
            elif status_num == 2 and title:
                score = 30 + (2 if is_cur else 0)
            elif status_num == 5 and title:
                score = 20 + (2 if is_cur else 0)
            elif is_cur:
                score = 10 if status_num in (2, 4, 5) else 1
            else:
                score = 0
            if score > best_score:
                best_score = score
                best = (s, info, props, status_num)
        except Exception:
            continue
    return best


async def _fetch_media_session():
    empty = {
        "active": False, "playing": False, "status_num": 0, "title": "", "artist": "",
        "album": "", "position": 0.0, "duration": 0.0, "thumbnail": "", "c1": "", "c2": "",
    }
    try:
        from winsdk.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as MediaManager
        mgr = await asyncio.wait_for(MediaManager.request_async(), timeout=1.5)
        picked = await _pick_best_smtc_session(mgr)
        if not picked:
            return empty
        s, info, props, status_num = picked
        tl = s.get_timeline_properties()
        # WinRT GlobalSystemMediaTransportControlsSessionPlaybackStatus: CHANGING=2, PLAYING=4, PAUSED=5
        playing = (status_num == 4)
        pos = tl.position.total_seconds() if tl and hasattr(tl, "position") else 0.0
        dur = tl.end_time.total_seconds() if tl and hasattr(tl, "end_time") else 0.0
        title = (getattr(props, "title", "") or "") if props else ""
        artist = (getattr(props, "artist", "") or "") if props else ""
        album = (getattr(props, "album_title", "") or "") if props else ""
        active = bool(title and status_num in (4, 5))

        thumb_uri, c1, c2 = "", "", ""
        if active:
            thumb_ref = getattr(props, "thumbnail", None) if props else None
            app_id = str(getattr(s, "source_app_user_model_id", "") or "")
            cache_key = (app_id, title.strip(), artist.strip())
            now_mono = time.monotonic()
            with _media_cache_lock:
                cached = _MEDIA_ART_CACHE.get(cache_key)
                fail_until = _MEDIA_THUMB_FAIL_UNTIL.get(cache_key, 0.0)
            if cached and (cached.get("thumbnail") or not thumb_ref or now_mono < fail_until):
                thumb_uri = cached["thumbnail"]
                c1 = cached["c1"]
                c2 = cached["c2"]
            else:
                raw_bytes = await _read_thumbnail_bytes(thumb_ref) if thumb_ref else b""
                thumb_uri, c1, c2 = _extract_art_and_palette(raw_bytes, title, artist)
                with _media_cache_lock:
                    if thumb_ref and not raw_bytes:
                        if len(_MEDIA_THUMB_FAIL_UNTIL) >= 32:
                            try:
                                _MEDIA_THUMB_FAIL_UNTIL.pop(next(iter(_MEDIA_THUMB_FAIL_UNTIL)))
                            except Exception:
                                _MEDIA_THUMB_FAIL_UNTIL.clear()
                        _MEDIA_THUMB_FAIL_UNTIL[cache_key] = now_mono + 10.0
                    else:
                        _MEDIA_THUMB_FAIL_UNTIL.pop(cache_key, None)
                    if len(_MEDIA_ART_CACHE) >= 24:
                        try:
                            _MEDIA_ART_CACHE.pop(next(iter(_MEDIA_ART_CACHE)))
                        except Exception:
                            _MEDIA_ART_CACHE.clear()
                    _MEDIA_ART_CACHE[cache_key] = {"thumbnail": thumb_uri, "c1": c1, "c2": c2}

        return {
            "active": active,
            "playing": playing,
            "status_num": status_num,
            "title": title,
            "artist": artist,
            "album": album,
            "position": round(pos, 1),
            "duration": round(dur, 1),
            "thumbnail": thumb_uri,
            "c1": c1,
            "c2": c2,
        }
    except Exception:
        return empty


def media_poll_loop():
    """Persistent background event loop for Windows 11 media session polling."""
    if IS_WIN:
        try:
            ctypes.windll.ole32.CoInitializeEx(0, 0x0)  # COINIT_MULTITHREADED for WinRT async ops
        except Exception:
            pass
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def _poll():
        changing_until = 0.0
        while True:
            try:
                m = await _fetch_media_session()
                now = time.time()
                with _ui_lock:
                    prev = dict(STATE.get("media", {}) or {})
                was_active = bool(prev.get("active", False))
                was_playing = bool(prev.get("playing", False))
                was_title = prev.get("title", "")
                was_artist = prev.get("artist", "")
                was_thumb = prev.get("thumbnail", "")
                was_c1 = prev.get("c1", "")
                was_c2 = prev.get("c2", "")

                # Grace window (~1.5s) across SMTC CHANGING=2 track transitions so pill does not bounce 360->300->360
                if m.get("status_num") == 2 and was_active:
                    if changing_until <= 0.0:
                        changing_until = now + 1.5
                    if now < changing_until:
                        m = dict(prev)
                        m["playing"] = False
                        m["status_num"] = 2
                else:
                    changing_until = 0.0

                with _ui_lock:
                    STATE["media"] = m
                if not STATE["expanded"] and not STATE.get("hovering", False):
                    if was_active != m["active"]:
                        refresh_pill_geometry(animate=True)
                changed = (
                    was_active != m["active"]
                    or was_playing != m["playing"]
                    or was_title != m["title"]
                    or was_artist != m["artist"]
                    or was_thumb != m.get("thumbnail", "")
                    or was_c1 != m.get("c1", "")
                    or was_c2 != m.get("c2", "")
                    or (STATE.get("hovering") and m["playing"] and prev.get("position") != m.get("position"))
                )
                if changed:
                    push_ui()
            except Exception:
                pass
            await asyncio.sleep(0.5)

    try:
        loop.run_until_complete(_poll())
    finally:
        loop.close()


def media_control_cmd(action: str):
    async def _cmd():
        try:
            from winsdk.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as MediaManager
            mgr = await MediaManager.request_async()
            picked = await _pick_best_smtc_session(mgr)
            s = picked[0] if picked else mgr.get_current_session()
            if not s:
                return
            if action == "toggle":
                await s.try_toggle_play_pause_async()
            elif action == "next":
                await s.try_skip_next_async()
            elif action == "prev":
                await s.try_skip_previous_async()
        except Exception:
            pass
    def _runner():
        with com_thread_scope():
            asyncio.run(_cmd())
    threading.Thread(target=_runner, daemon=True).start()


# ----------------------------------------------------------------------------
# UI bridge + housekeeping
# ----------------------------------------------------------------------------
class AeroJsApi:
    def set_expanded(self, expand):
        apply_win32_geometry(bool(expand), hover=False)

    def toggle_deck(self):
        toggle_deck()

    def set_island_hover(self, hover):
        if STATE["expanded"]:
            return
        apply_win32_geometry(expand=False, hover=bool(hover), animate=True)

    def media_toggle(self):
        media_control_cmd("toggle")

    def media_next(self):
        media_control_cmd("next")

    def media_prev(self):
        media_control_cmd("prev")

    def activate_listening(self):
        switch_to_live_listen(expand=False)

    def enter_standby(self):
        switch_to_standby()

    def submit_text(self, text):
        if str(text).strip():
            submit_utterance(("text", str(text).strip()))

    def save_key(self, key_str):
        raw = str(key_str or "").strip()
        m_gem = re.search(r"(AIza[0-9A-Za-z_\-]{20,})", raw)
        m_groq = re.search(r"(gsk_[A-Za-z0-9_\-]{20,})", raw)
        if m_gem:
            gem_val = m_gem.group(1)
            os.environ["GEMINI_API_KEY"] = gem_val
            env_path = os.path.join(BASE_DIR, ".env")
            with _env_lock:
                lines = []
                if os.path.exists(env_path):
                    try:
                        with open(env_path, "r", encoding="utf-8-sig", errors="ignore") as f:
                            for ln in f:
                                s = ln.strip()
                                if s.startswith("GEMINI_API_KEY") or re.fullmatch(r"AIza[0-9A-Za-z_\-]{20,}", s):
                                    continue
                                lines.append(ln.rstrip("\r\n"))
                    except Exception:
                        lines = []
                lines.append(f"GEMINI_API_KEY={gem_val}")
                with open(env_path, "w", encoding="utf-8") as f:
                    f.write("\n".join(l for l in lines if l.strip()) + "\n")
            add_log("SYSTEM", "Gemini API key saved.")
            MODELS.clear_bans()
            ok = True
        elif m_groq:
            groq_val = m_groq.group(1)
            env_path = os.path.join(BASE_DIR, ".env")
            with _env_lock:
                if os.path.exists(env_path):
                    try:
                        with open(env_path, "r", encoding="utf-8-sig", errors="ignore") as f:
                            cleaned = [
                                ln.rstrip("\r\n") for ln in f
                                if ln.strip() and not re.fullmatch(r"gsk_[A-Za-z0-9_\-]{20,}", ln.strip())
                            ]
                        with open(env_path, "w", encoding="utf-8") as f:
                            f.write(("\n".join(cleaned) + "\n") if cleaned else "")
                    except Exception:
                        pass
                save_groq_key(groq_val)
            add_log("SYSTEM", "Groq API key saved.")
            MODELS.clear_bans()
            ok = True
        else:
            add_log("SYSTEM", "Unrecognized key format (expecting gsk_ or AIza).")
            ok = False
        push_ui()
        return ok

    def toggle_ghost(self):
        threading.Thread(target=set_ghost_mode, args=(None,), daemon=True).start()

    def set_opacity(self, pill_val, war_val=None):
        try:
            if pill_val is not None:
                STATE["opacity"] = max(0.35, min(0.95, float(pill_val)))
            if war_val is not None:
                STATE["war_opacity"] = max(0.35, min(0.98, float(war_val)))
        except Exception:
            return
        if IS_WIN:
            set_window_opacity(desired_opacity())
        push_ui()

    def set_persona(self, persona):
        chosen = voice_engine.set_persona(str(persona or "miss_minutes"))
        with _ui_lock:
            STATE["persona"] = chosen
        label = "Miss Minutes" if chosen == "miss_minutes" else chosen.capitalize()
        add_log("VOICE", f"Persona switched to {label}.")
        show_toast("VOICE", f"Persona: {label}", "DONE", 1.8)

    def reset_chat(self):
        try:
            reset_conversation()
        except Exception:
            pass
        with _chat_lock:
            STATE["chat"] = []
            STATE["_ui_seq"] = int(STATE.get("_ui_seq", 0)) + 1
        STATE["last_traces"] = []
        STATE["reply_text"] = ""
        STATE["reply_hold_until"] = 0.0
        STATE["route"] = "idle"
        add_log("SYSTEM", "Conversation reset.")
        push_ui()

    def move_island(self, dx, dy):
        if STATE.get("expanded") or not IS_WIN:
            return
        try:
            fx, fy = float(dx), float(dy)
        except Exception:
            return
        if fx == 0.0 and fy == 0.0:
            return
        with _geo_lock:
            u = ctypes.windll.user32
            sw, sh, k = u.GetSystemMetrics(0), u.GetSystemMetrics(1), get_dpi_scale()
            ndx, ndy = int(round(fx * k)), int(round(fy * k))
            if ndx == 0 and ndy == 0:
                return
            with _ui_lock:
                has_media = bool(STATE.get("media", {}).get("active", False))
            is_listening = bool(STATE.get("listening", False))
            has_toast = _toast_active()
            hover = bool(STATE.get("hovering", False))
            _, _, tw, th, tr = _target_rect(False, hover, has_media, is_listening, has_toast)
            bx, by = (sw - tw) // 2, int(6 * k)
            cur = STATE.get("pill_offset") or [0, 0]
            ox = max(-bx, min(max(0, sw - tw) - bx, int(cur[0]) + ndx))
            oy = max(-by, min(max(0, sh - th) - by, int(cur[1]) + ndy))
            STATE["pill_offset"] = [ox, oy]
            hwnd = find_process_hwnd()
            if hwnd:
                tx, ty, tw, th, tr = _target_rect(False, hover, has_media, is_listening, has_toast)
                _apply_rect(hwnd, tx, ty, tw, th, tr, dwm_round=False)

    def reset_position(self):
        STATE["pill_offset"] = [0, 0]
        if not STATE.get("expanded"):
            threading.Thread(target=refresh_pill_geometry, args=(True,), daemon=True).start()
        push_ui()

    def quick_action(self, kind, payload=""):
        act = str(kind or "").strip().lower()
        arg = str(payload or "").strip()

        def _run():
            try:
                if act in ("gemini_neon", "arrange_split", "self_heal", "open_antigravity"):
                    collapse_for_action_cb()
                if act == "self_heal":
                    set_agent("NOVA", "EXECUTING", "Self-heal via Antigravity")
                    push_ui()
                    res = execute_antigravity_tool(arg or "Diagnose and fix recent Aero OS runtime errors.", self_heal=True)
                    set_agent("NOVA", "DONE", res[:52])
                    add_log("NOVA", res)
                    _append_chat("assistant", res, source="action", model="NOVA // ANTIGRAVITY")
                    show_toast("ANTIGRAVITY", res[:68], "DONE", 3.2)
                elif act == "open_antigravity":
                    set_agent("NOVA", "EXECUTING", "Opening Antigravity")
                    push_ui()
                    res = execute_antigravity_tool(arg, self_heal=False)
                    set_agent("NOVA", "DONE", res[:52])
                    add_log("NOVA", res)
                    _append_chat("assistant", res, source="action", model="NOVA // ANTIGRAVITY")
                    show_toast("ANTIGRAVITY", res[:68], "DONE", 3.2)
                elif act == "gemini_neon":
                    set_agent("PULSE", "EXECUTING", "Launching Gemini Neon")
                    push_ui()
                    res = execute_gemini_neon_tool(arg)
                    set_agent("PULSE", "DONE", res[:52])
                    add_log("PULSE", res)
                    _append_chat("assistant", res, source="action", model="PULSE // GEMINI NEON")
                    show_toast("GEMINI NEON", res[:68], "DONE", 3.2)
                elif act == "arrange_split":
                    set_agent("VIBE", "EXECUTING", "Arranging desktop windows")
                    push_ui()
                    res = arrange_windows(arg or "split")
                    set_agent("VIBE", "DONE", res[:52])
                    add_log("VIBE", res)
                    _append_chat("assistant", res, source="action", model="VIBE // WINDOW MGR")
                    show_toast("LAYOUT", res[:68], "DONE", 3.0)
                else:
                    add_log("WARN", f"Unknown quick_action: {act}")
            except Exception as e:
                add_log("ERROR", f"{act}: {e}")
                show_toast("ERROR", str(e)[:64], "ERROR", 3.2)
            finally:
                push_ui()

        threading.Thread(target=_run, daemon=True).start()

    def kill_aero(self):
        hard_kill_aero()

    def list_mic_devices(self):
        return [
            {
                "index": d["index"],
                "name": d["name"],
                "host_api": d["host_api"],
                "channels": d["channels"],
                "default": d["is_default"],
                "selected": d["name"] == STATE.get("mic_device"),
            }
            for d in list_input_devices()
            if d["supported_16k"] and d["score"] > -200 and "wdm-ks" not in d["host_api"].lower()
        ]

    def set_mic_device(self, idx):
        if idx is None or str(idx).strip() in ("", "-1", "auto"):
            STATE["mic_index"] = None
        else:
            try:
                val = int(idx)
            except Exception:
                return False
            devs = list_input_devices()
            valid = {d["index"]: d for d in devs if d["supported_16k"] and d["score"] > -200}
            if val not in valid:
                return False
            STATE["mic_index"] = val
        if ENGINE and hasattr(ENGINE, "request_reopen"):
            ENGINE.request_reopen()
        push_ui()
        return True

    def focus_input(self):
        threading.Thread(target=focus_quick_type, daemon=True).start()


def ui_pump():
    """20 Hz mic level for the avatar, 1 Hz full telemetry, reassert Always-On-Top."""
    tick = 0
    was_toast = False
    while True:
        time.sleep(0.05)
        tick += 1
        win = STATE.get("win")
        if not win:
            continue
        has_toast = _toast_active()
        if was_toast and not has_toast:
            was_toast = False
            threading.Thread(target=refresh_pill_geometry, args=(True,), daemon=True).start()
        elif has_toast:
            was_toast = True
        try:
            with _ui_lock:
                lvl = STATE["level"] if STATE["mode"] != "STANDBY" or STATE["listening"] else STATE["level"] * 0.5
            win.evaluate_js(f"window.setLevel&&window.setLevel({lvl:.3f});")
        except Exception:
            pass
        if tick % 20 == 0:
            with _geo_lock:
                hwnd = find_process_hwnd()
                if hwnd:
                    apply_toolwindow_and_topmost(hwnd, frame_changed=False)
            now = time.time()
            with _ui_lock:
                for name, a in STATE["agents"].items():
                    if name != "AERO" and a["status"] in ("DONE", "ONLINE", "ERROR") and now - a["ts"] > 6:
                        a["status"] = "IDLE"
            push_ui()


def on_window_ready(start_live: bool):
    for _ in range(60):
        hwnd = find_process_hwnd()
        if hwnd:
            apply_toolwindow_and_topmost(hwnd, frame_changed=True)
            break
        time.sleep(0.1)
    apply_win32_geometry(False, hover=False, animate=False)
    push_ui()
    if start_live:
        switch_to_live_listen(expand=False)


def main():
    global ENGINE
    if not IS_WIN:
        print("Aero OS targets Windows 11 (Win32, UIAutomation, WebView2).")
        return 1
    if not acquire_instance_lock():
        print("Another Aero instance holds the lock; exiting.")
        return 1
    cleanup_stale_audio()
    import webview

    k = get_dpi_scale()
    u = ctypes.windll.user32
    iw, ih = int(300 * k), int(36 * k)
    api = AeroJsApi()
    win = webview.create_window(
        WINDOW_TITLE, url=os.path.join(BASE_DIR, "ui.html"), js_api=api,
        width=iw, height=ih, x=(u.GetSystemMetrics(0) - iw) // 2, y=int(6 * k),
        min_size=(150, 32), frameless=True, on_top=True, easy_drag=False, background_color="#000000")
    STATE["win"] = win

    register_timer_callback(_on_timer_complete)
    voice_engine.warm_up(blocking=False)
    freefall_rt.ensure_screen_ring_started()
    ENGINE = VoiceEngine(
        lambda item: submit_utterance(("audio", item)),
        lambda: STATE["speaking"],
        _on_barge_in,
        _on_level,
        early_transcribe_fn=transcribe,
    )
    for fn in (hotkey_thread, worker_loop, ui_pump, media_poll_loop, _ipc_server, ENGINE.run):
        threading.Thread(target=fn, daemon=True).start()

    start_live = "--live" in sys.argv
    webview.start(lambda: on_window_ready(start_live), debug=False)
    hard_kill_aero()
    return 0


if __name__ == "__main__":
    sys.exit(main())
