"""Aero OS v8 - frameless Dynamic Island / War Room shell, streaming voice engine, global hotkeys.

Voice pipeline (low latency, no prompt echo)
  mic (16 kHz, 30 ms frames) -> adaptive-noise-floor VAD with 450 ms pre-roll (first word never clipped)
  -> utterance gate (min voiced time) -> Groq Whisper (NO prompt parameter, verbose_json)
  -> hallucination filter (no_speech_prob / logprob / compression / repetition / TTS-echo)
  -> STANDBY: wake-word check ("Hey Aero" / "Jarvis")   LIVE: straight to the brain.
  The mic loop keeps running while Aero speaks, so speaking over it (barge-in) stops TTS instantly.

Hotkeys (global, registered with RegisterHotKey, polling fallback):
  Alt+A  live listening     Alt+S  standby     Alt+Q  hard kill (mic released)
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
                   report_stt_result, get_gemini_key, get_last_turn_traces,
                   reset_conversation, MODELS, GEMINI_BASE)
from tools import (get_active_timers, register_timer_callback, com_thread_scope,
                   arrange_windows, execute_antigravity_tool, execute_gemini_neon_tool)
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
    "started": time.time(), "route": "idle", "route_ok": False,
    "pill_text": "STANDBY  //  SAY 'HEY AERO' OR ALT+A",
    "status_title": "STANDBY // ALT+A OR SAY 'HEY AERO'",
    "subtitle": "Alt+A live | Alt+S standby | Alt+G ghost | Alt+Q quit",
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
    "logs": ["[SYSTEM] Aero Glass Deck online. Alt+A live | Alt+S standby | Alt+G ghost | Alt+Q quit."],
    "agents": {k: {"status": "STANDBY" if k == "AERO" else "IDLE", "task": v, "runs": 0, "last_ms": 0, "ts": 0.0}
               for k, v in AGENT_ROLES.items()},
    "media": {"active": False, "playing": False, "title": "", "artist": "", "album": "", "position": 0.0, "duration": 0.0},
}
UTT_Q: "queue.Queue[tuple[str, object]]" = queue.Queue(maxsize=3)
LAST_SPOKEN = {"text": "", "end": 0.0}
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
        u = ctypes.windll.user32
        if hasattr(u, "GetDpiForSystem"):
            dpi = u.GetDpiForSystem()
            if dpi:
                return max(1.0, dpi / 96.0)
        hdc = u.GetDC(0)
        dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)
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


def _target_rect(expand: bool = False, hover: bool = False, has_media: bool = False, listening: bool = False, has_toast: bool = False):
    u = ctypes.windll.user32
    sw, sh, k = u.GetSystemMetrics(0), u.GetSystemMetrics(1), get_dpi_scale()
    if expand:
        # Full War Room Glass Deck (centered)
        w, h = int(960 * k), int(620 * k)
        return (sw - w) // 2, (sh - h) // 2, w, h, int(24 * k)
    if hover:
        # Apple Dynamic Island Expanded Dropdown Card
        w, h = int(420 * k), int(164 * k)
        r = int(28 * k)
    elif has_toast:
        # Compact pill + anchored DONE / TIMER dropdown toast card
        w, h = int(380 * k), int(72 * k)
        r = int(20 * k)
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
    u = ctypes.windll.user32
    u.MoveWindow(hwnd, int(x), int(y), int(w), int(h), True)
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
        rgn = ctypes.windll.gdi32.CreateRoundRectRgn(0, 0, int(w) + 1, int(h) + 1, int(r) * 2, int(r) * 2)
        if rgn and not u.SetWindowRgn(hwnd, rgn, True):
            ctypes.windll.gdi32.DeleteObject(rgn)


def _toast_active(now: float | None = None) -> bool:
    with _ui_lock:
        t = dict(STATE.get("toast") or {})
    return bool(t.get("title") and (now or time.time()) < t.get("until", 0.0))


def desired_opacity() -> float:
    if STATE.get("ghost") and not STATE["expanded"]:
        return 0.48
    if STATE["expanded"]:
        return max(0.35, min(0.98, float(STATE.get("war_opacity", 0.88))))
    if STATE.get("hovering"):
        return 0.90
    if STATE["listening"] or STATE["mode"] != "STANDBY" or _toast_active():
        return 0.84
    return max(0.35, min(0.95, float(STATE.get("opacity", 0.74))))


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
        media_out = dict(STATE.get("media") or {"active": False, "playing": False, "title": "", "artist": "", "album": "", "position": 0.0, "duration": 0.0})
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
            "latency_ms": STATE["latency_ms"], "route": STATE["route"], "mic_ok": STATE["mic_ok"],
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
    threading.Thread(target=speak_sync, args=(f"Sir, your {label} timer is complete.", True), daemon=True).start()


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
    set_agent("AERO", "STANDBY", "Wake-word passive mode")
    add_log("SYSTEM", "Standby (Alt+S).")
    set_mode("STANDBY", "STANDBY // SAY 'HEY AERO' OR ALT+A", "Listening passively for the wake word",
             "STANDBY  //  SAY 'HEY AERO' OR ALT+A")
    threading.Thread(target=play_ui_chime, args=(False,), daemon=True).start()
    apply_win32_geometry(False)
    STATE["expanded"] = False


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
    now = time.time()
    if now - _last_deck_toggle < 0.35:
        return
    _last_deck_toggle = now
    new_expand = not STATE["expanded"]
    apply_win32_geometry(expand=new_expand)
    if new_expand:
        hwnd = find_process_hwnd()
        if hwnd:
            try:
                ctypes.windll.user32.ShowWindow(hwnd, 5)
                ctypes.windll.user32.BringWindowToTop(hwnd)
                ctypes.windll.user32.SetForegroundWindow(hwnd)
            except Exception:
                pass


def switch_to_live_listen(expand: bool = False):
    global _last_live_trigger
    now = time.time()
    if now - _last_live_trigger < 0.35 and STATE["listening"] and STATE["expanded"] == bool(expand):
        return
    _last_live_trigger = now
    _interrupt_tts()                  # barge-in over any speech
    STATE["listening"] = True
    STATE["heard_text"] = ""
    set_agent("AERO", "LISTENING", "Live continuous conversation")
    add_log("SYSTEM", "Live listening (Alt+A).")
    set_mode("LISTENING", "LIVE // SPEAK FREELY", "Hands-free. Alt+S or 'go to standby' to stop",
             "LIVE  //  SPEAK FREELY")
    threading.Thread(target=play_ui_chime, args=(True,), daemon=True).start()
    apply_win32_geometry(expand=bool(expand))
    hwnd = find_process_hwnd()
    if hwnd:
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

    if _cancelled_before_start():
        _append_chat("assistant", display_text, source="voice", model=used_model, ms=used_ms, traces=traces)
        STATE["reply_text"] = clean
        STATE["reply_hold_until"] = time.time() + 6.5
        if STATE["mode"] in ("THINKING", "ACTING"):
            set_mode("LISTENING" if STATE["listening"] else "STANDBY")
        else:
            push_ui()
        return

    with _tts_lock:
        if priority:
            STATE["interrupt"].clear()
        elif _cancelled_before_start():
            _append_chat("assistant", display_text, source="voice", model=used_model, ms=used_ms, traces=traces)
            STATE["reply_text"] = clean
            STATE["reply_hold_until"] = time.time() + 6.5
            if STATE["mode"] in ("THINKING", "ACTING"):
                set_mode("LISTENING" if STATE["listening"] else "STANDBY")
            else:
                push_ui()
            return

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
            STATE["speaking"] = False
            STATE["heard_text"] = ""
            STATE["reply_text"] = clean
            STATE["reply_hold_until"] = time.time() + 6.5
            if flags["started"]:
                with _ui_lock:
                    LAST_SPOKEN.update(text=clean, end=time.time())
                if ENGINE:
                    ENGINE.mute_until = time.time() + 0.8       # ignore the speaker tail
            if STATE.get("mode") == "SPEAKING":
                if STATE["listening"]:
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
    if any(k in low for k in ("go to standby", "enter standby", "standby mode", "go to sleep", "stop listening")) or low == "standby":
        _append_chat("user", heard, source=source)
        speak_sync("Standing by, sir.", priority=True)
        switch_to_standby()
        return
    COLLAPSE_TRIGGERS = (
        "minimize war room", "collapse war room", "close war room", "hide war room",
        "minimize warroom", "collapse warroom", "close warroom",
        "minimize deck", "collapse deck", "close deck",
        "minimize the deck", "collapse the deck", "close the deck",
        "island mode", "back to island", "go to island", "switch to island",
        "open island", "collapse aero", "island",
    )
    EXPAND_TRIGGERS = (
        "expand war room", "open war room", "show war room", "expand aero", "open glass deck",
        "expand deck", "open deck", "show deck", "expand the deck", "open the deck", "show the deck",
        "expand yourself", "expand dynamic island",
        "tech button", "deck button", "show warroom", "open warroom", "expand warroom",
    )
    if any(k in low for k in COLLAPSE_TRIGGERS):
        _append_chat("user", heard, source=source)
        apply_win32_geometry(False)
        push_ui()
        speak_sync("Back to the island, sir.", priority=True)
        return
    if any(k in low for k in EXPAND_TRIGGERS):
        _append_chat("user", heard, source=source)
        apply_win32_geometry(True)
        push_ui()
        speak_sync("War room expanded, sir.", priority=True)
        return
    if any(k in low for k in ("shutdown aero", "shut down aero", "kill aero", "terminate aero")):
        _append_chat("user", heard, source=source)
        speak_sync("Powering down, sir.", priority=True)
        hard_kill_aero()

    with _tts_cancel_lock:
        STATE["interrupt"].clear()
        turn_seq = _tts_cancel_seq

    STATE["route"] = "idle"
    STATE["route_ok"] = False
    STATE["heard_text"] = heard[:120]
    STATE["reply_text"] = ""
    STATE["reply_hold_until"] = time.time() + 6.5
    _append_chat("user", heard, source=source)
    set_agent("AERO", "THINKING", heard)
    add_log("DEVANG", heard)
    set_mode("THINKING", "ANALYZING...", f'You: "{heard}"', f'"{heard[:32]}"')
    try:
        if "stop_event" in inspect.signature(process_directive).parameters:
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
    speak_sync(reply, traces=traces, model=used_model, latency_ms=STATE.get("latency_ms", 0), cancel_seq=turn_seq)


# ----------------------------------------------------------------------------
# Transcription + hallucination filtering
# ----------------------------------------------------------------------------
_HALLUCINATIONS = {
    "you", "thank you", "thanks", "thanks for watching", "thank you for watching", "bye", "bye bye",
    "okay", "ok", "um", "uh", "hmm", "mm", "mhm", "so", "the", "i", "oh",
    "subtitles by the amaraorg community", "blank audio", "music", "silence",
}


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9']+", text.lower()))


_ECHO_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "it", "to", "in", "on", "of", "for",
    "and", "sir", "me", "my", "you", "your", "i", "we", "that", "this",
}


def is_hallucination(text: str, segments=None) -> bool:
    n = _norm(text)
    if not n:
        return True
    if n in _STOP_WORDS:
        return False
    if n in _HALLUCINATIONS:
        return True
    words = n.split()
    if len(words) >= 4 and len(set(words)) <= max(1, len(words) // 4):   # "aero aero aero aero ..."
        return True
    if segments:
        if all((s.get("no_speech_prob") or 0) > 0.6 and (s.get("avg_logprob") or 0) < -0.8 for s in segments):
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


def transcribe(pcm: bytes, rate: int) -> str | None:
    global _http
    import requests
    if _http is None:
        _http = requests.Session()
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
            if not model or model in tried:
                continue
            tried.add(model)
            try:
                r = _http.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {key}"},
                    files={"file": ("speech.wav", wav, "audio/wav")},
                    # Deliberately NO "prompt": priming Whisper with names made it echo them on silence.
                    data={"model": model, "language": "en", "temperature": "0",
                          "response_format": "verbose_json"},
                    timeout=6)
                if r.status_code == 200:
                    try:
                        report_stt_result(model, 200)
                    except Exception:
                        pass
                    j = r.json()
                    txt = (j.get("text") or "").strip()
                    return None if is_hallucination(txt, j.get("segments")) else txt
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
                        if cm and cm not in tried and cm not in queue_models:
                            queue_models.append(cm)
                except Exception:
                    pass
                for fb in ("whisper-large-v3-turbo", "whisper-large-v3", "distil-whisper-large-v3-en"):
                    if fb not in tried and fb not in queue_models:
                        queue_models.append(fb)
    gem_key = ""
    try:
        gem_key = get_gemini_key()
    except Exception:
        gem_key = ""
    if gem_key:
        try:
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
            r = _http.post(
                f"{GEMINI_BASE}/models/gemini-3.5-transcribe:generateContent",
                headers={"x-goog-api-key": gem_key, "Content-Type": "application/json"},
                json=gem_payload,
                timeout=8,
            )
            if r.status_code == 200:
                parts = r.json()["candidates"][0]["content"].get("parts", [])
                txt = " ".join(
                    p.get("text", "") for p in parts
                    if isinstance(p, dict) and not p.get("thought")
                ).strip()
                if txt:
                    return None if is_hallucination(txt) else txt
            else:
                log_comms("STT_WARN", f"gemini-3.5-transcribe HTTP {r.status_code}: {r.text[:100]}")
        except Exception as e:
            log_comms("STT_ERR", f"gemini-3.5-transcribe: {e}")
    try:                                    # offline-ish fallback
        import speech_recognition as sr
        txt = sr.Recognizer().recognize_google(sr.AudioData(pcm, rate, 2), language="en-IN").strip()
        return None if is_hallucination(txt) else txt
    except Exception:
        return None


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


def handle_audio(pcm: bytes, rate: int):
    dur = len(pcm) / 2 / rate
    if not STATE["listening"] and dur > 9:
        return
    t0 = time.time()
    heard = transcribe(pcm, rate)
    if not heard:
        return
    log_comms("STT", f"{heard} ({int((time.time() - t0) * 1000)}ms, {dur:.1f}s audio)")
    if STATE["listening"]:
        if heard.lower().strip(" .,!?") in _STOP_WORDS:
            STATE["heard_text"] = ""
            with _held_lock:
                if _HELD_UTT["timer"]:
                    _HELD_UTT["timer"].cancel()
                _HELD_UTT["text"] = ""
                _HELD_UTT["timer"] = None
            execute_turn(heard)
            return
        with _held_lock:
            prev = _HELD_UTT["text"]
            if _HELD_UTT["timer"]:
                _HELD_UTT["timer"].cancel()
                _HELD_UTT["timer"] = None
            combined = f"{prev} {heard}".strip() if prev else heard
            if not prev and should_hold_partial(combined):
                _HELD_UTT["text"] = combined
                t = threading.Timer(1.4, _flush_held_utterance)
                t.daemon = True
                t.start()
                _HELD_UTT["timer"] = t
                STATE["heard_text"] = ""
                STATE["pill_text"] = f'"{combined}..."'
                push_ui()
                return
            _HELD_UTT["text"] = ""
        STATE["heard_text"] = combined[:120]
        execute_turn(combined, source="voice")
        return
    ok, rest = find_wake(heard)
    if not ok:
        return                                         # standby: ignore everything but the wake word
    log_comms("WAKE_WORD", heard)
    switch_to_live_listen()
    rest_norm = _norm(rest)
    if len(rest.split()) >= 2 or (len(rest_norm) >= 3 and rest_norm not in _HALLUCINATIONS):
        execute_turn(rest, source="voice")


def worker_loop():
    with com_thread_scope():
        while True:
            kind, payload = UTT_Q.get()
            try:
                if kind in ("text", "typed"):
                    execute_turn(str(payload), source="text")
                elif kind == "voice_text":
                    execute_turn(str(payload), source="voice")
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


class VoiceEngine:
    RATE = 16000
    FRAME = 480                 # 30 ms
    PREROLL = 15                # 450 ms kept before speech onset
    START_FRAMES = 3            # 90 ms of voice starts an utterance
    BARGE_FRAMES = 9            # 270 ms of loud voice over TTS = barge-in
    END_SILENCE = 25            # 750 ms of silence ends it
    MIN_VOICED = 8              # < 240 ms of voice is a click/cough, discarded
    MAX_FRAMES = 500            # 15 s hard cap
    MIN_ABS, FLOOR_K = 380.0, 2.8
    SPEAK_ABS, SPEAK_K = 2200.0, 6.0

    def __init__(self, on_utterance, is_speaking, on_barge_in, on_level):
        self.on_utterance, self.is_speaking = on_utterance, is_speaking
        self.on_barge_in, self.on_level = on_barge_in, on_level
        self.mute_until = 0.0
        self._stop = threading.Event()
        self.floor = 300.0

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            pa = stream = None
            try:
                import pyaudio
                pa = pyaudio.PyAudio()
                stream = pa.open(format=pyaudio.paInt16, channels=1, rate=self.RATE, input=True,
                                 frames_per_buffer=self.FRAME)
                STATE["mic_ok"] = True
                self._loop(stream)
            except Exception as e:
                STATE["mic_ok"] = False
                log_comms("MIC_ERR", f"{type(e).__name__}: {e}")
                add_log("MIC", "Microphone unavailable, retrying...")
                time.sleep(3)
            finally:
                try:
                    if stream:
                        stream.stop_stream()
                        stream.close()
                    if pa:
                        pa.terminate()
                except Exception:
                    pass

    def _loop(self, stream):
        pre = deque(maxlen=self.PREROLL)
        frames: list[bytes] = []
        in_speech, starts, voiced, silence, n = False, 0, 0, 0, 0
        while not self._stop.is_set():
            data = stream.read(self.FRAME, exception_on_overflow=False)
            rms = frame_rms(data)
            n += 1
            self.on_level(rms)
            speaking = self.is_speaking()
            muted = time.time() < self.mute_until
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
                    frames = list(pre)[-(8 if speaking else self.PREROLL):]
                    if speaking:
                        self.on_barge_in()
            else:
                frames.append(data)
                if loud:
                    voiced, silence = voiced + 1, 0
                else:
                    silence += 1
                if silence >= self.END_SILENCE or len(frames) >= self.MAX_FRAMES:
                    keep = frames[:len(frames) - max(0, silence - 7)]      # trim silent tail, keep 210 ms
                    if voiced >= self.MIN_VOICED:
                        self.on_utterance((b"".join(keep), self.RATE))
                    in_speech, starts, voiced, silence = False, 0, 0, 0
                    frames = []
                    pre.clear()


def _on_level(rms: float):
    STATE["level"] = min(1.0, (rms / 5000.0) ** 0.6)


def _on_barge_in():
    _interrupt_tts()
    add_log("VOICE", "Barge-in detected.")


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
    prev = {"a": False, "s": False, "g": False}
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
                ):
                    cur = down(vk)
                    if cur and not prev[name]:
                        threading.Thread(target=fn, daemon=True).start()
                    prev[name] = cur
            else:
                prev["a"] = prev["s"] = prev["g"] = False
        except Exception:
            pass
        time.sleep(0.02)


# ----------------------------------------------------------------------------
# Live Windows 11 Media Transport Controls (SMTC) Loop
# ----------------------------------------------------------------------------
async def _fetch_media_session():
    try:
        from winsdk.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as MediaManager
        mgr = await MediaManager.request_async()
        s = mgr.get_current_session()
        if not s:
            return {"active": False, "playing": False, "status_num": 0, "title": "", "artist": "", "album": "", "position": 0.0, "duration": 0.0}
        props = await s.try_get_media_properties_async()
        info = s.get_playback_info()
        tl = s.get_timeline_properties()
        status_num = int(getattr(info, "playback_status", 0) or 0)
        # WinRT GlobalSystemMediaTransportControlsSessionPlaybackStatus: CHANGING=2, PLAYING=4, PAUSED=5
        playing = (status_num == 4)
        pos = tl.position.total_seconds() if tl and hasattr(tl, "position") else 0.0
        dur = tl.end_time.total_seconds() if tl and hasattr(tl, "end_time") else 0.0
        title = props.title or ""
        artist = props.artist or ""
        active = bool(title and status_num in (4, 5))
        return {
            "active": active,
            "playing": playing,
            "status_num": status_num,
            "title": title,
            "artist": artist,
            "album": props.album_title or "",
            "position": round(pos, 1),
            "duration": round(dur, 1),
        }
    except Exception:
        return {"active": False, "playing": False, "status_num": 0, "title": "", "artist": "", "album": "", "position": 0.0, "duration": 0.0}


def media_poll_loop():
    """Persistent background event loop for Windows 11 media session polling."""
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
                if was_active != m["active"] or was_playing != m["playing"] or was_title != m["title"]:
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
            s = mgr.get_current_session()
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
    threading.Thread(target=lambda: asyncio.run(_cmd()), daemon=True).start()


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
        else:
            save_groq_key(raw)
            add_log("SYSTEM", "API key checked.")
        push_ui()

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
        chosen = voice_engine.set_persona(str(persona or "jarvis"))
        STATE["persona"] = chosen
        add_log("VOICE", f"Persona switched to {chosen.upper()}.")
        show_toast("VOICE", f"Persona: {chosen.capitalize()}", "DONE", 1.8)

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
                if act in ("gemini_neon", "arrange_split"):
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
            lvl = STATE["level"] if STATE["mode"] != "STANDBY" or STATE["listening"] else STATE["level"] * 0.5
            with _ui_lock:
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
    ENGINE = VoiceEngine(lambda item: submit_utterance(("audio", item)),
                         lambda: STATE["speaking"], _on_barge_in, _on_level)
    for fn in (hotkey_thread, worker_loop, ui_pump, media_poll_loop, _ipc_server, ENGINE.run):
        threading.Thread(target=fn, daemon=True).start()

    start_live = "--live" in sys.argv
    webview.start(lambda: on_window_ready(start_live), debug=False)
    hard_kill_aero()
    return 0


if __name__ == "__main__":
    sys.exit(main())
