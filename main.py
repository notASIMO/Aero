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
import queue
import socket
import signal
import ctypes
import asyncio
import difflib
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
                   get_active_model_label, pick_stt_model)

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
    "win": None, "hwnd": None, "expanded": False, "listening": False, "speaking": False,
    "interrupt": threading.Event(), "mode": "STANDBY", "level": 0.0, "mic_ok": True,
    "started": time.time(), "route": "idle",
    "pill_text": "STANDBY  //  SAY 'HEY AERO' OR ALT+A",
    "status_title": "STANDBY // ALT+A OR SAY 'HEY AERO'",
    "subtitle": "Alt+A live | Alt+S standby | Alt+Q quit",
    "latency_ms": 0,
    "logs": ["[SYSTEM] Aero Glass Deck online. Alt+A live | Alt+S standby | Alt+Q quit."],
    "agents": {k: {"status": "STANDBY" if k == "AERO" else "IDLE", "task": v, "runs": 0, "last_ms": 0, "ts": 0.0}
               for k, v in AGENT_ROLES.items()},
}
UTT_Q: "queue.Queue[tuple[str, object]]" = queue.Queue(maxsize=3)
LAST_SPOKEN = {"text": "", "end": 0.0}
_ui_lock = threading.Lock()
_geo_lock = threading.Lock()
_lock_sock = None
ENGINE = None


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
            p.terminate()
            p.wait(2)
    except Exception:
        pass


def acquire_instance_lock() -> bool:
    global _lock_sock
    for i in range(25):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", LOCK_PORT))
            s.listen(1)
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


def hard_kill_aero():
    """Alt+Q: release mic + audio, drop locks, exit immediately."""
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
    if hwnd:
        STATE["hwnd"] = hwnd
        return hwnd
    return 0


def get_dpi_scale() -> float:
    try:
        u = ctypes.windll.user32
        hdc = u.GetDC(0)
        dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)
        u.ReleaseDC(0, hdc)
        return max(1.0, dpi / 96.0)
    except Exception:
        return 1.0


def set_window_opacity(alpha: float):
    hwnd = find_process_hwnd()
    if not hwnd:
        return
    u = ctypes.windll.user32
    style = u.GetWindowLongW(hwnd, -20)
    u.SetWindowLongW(hwnd, -20, style | 0x00080000)  # WS_EX_LAYERED
    u.SetLayeredWindowAttributes(hwnd, 0, int(max(0.25, min(1.0, alpha)) * 255), 0x2)


def _target_rect(expand: bool):
    u = ctypes.windll.user32
    sw, sh, k = u.GetSystemMetrics(0), u.GetSystemMetrics(1), get_dpi_scale()
    if expand:
        w, h = int(940 * k), int(610 * k)
        return (sw - w) // 2, (sh - h) // 2, w, h, int(30 * k)
    w, h = int(490 * k), int(48 * k)
    return (sw - w) // 2, int(12 * k), w, h, h // 2


def _apply_rect(hwnd, x, y, w, h, r):
    u = ctypes.windll.user32
    u.MoveWindow(hwnd, int(x), int(y), int(w), int(h), True)
    rgn = ctypes.windll.gdi32.CreateRoundRectRgn(0, 0, int(w) + 1, int(h) + 1, int(r) * 2, int(r) * 2)
    u.SetWindowRgn(hwnd, rgn, True)  # pill / rounded-card silhouette, no square corners


def desired_opacity() -> float:
    if STATE["expanded"] or STATE["listening"] or STATE["mode"] != "STANDBY":
        return 1.0
    return 0.58  # idle standby island: sleek and see-through


def apply_win32_geometry(expand: bool, animate: bool = True):
    with _geo_lock:
        was = STATE["expanded"]
        STATE["expanded"] = bool(expand)
        hwnd = find_process_hwnd()
        if not hwnd:
            return
        try:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)
        except Exception:
            pass
        tx, ty, tw, th, tr = _target_rect(expand)
        rc = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rc))
        cx, cy, cw, ch = rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top
        cr = _target_rect(was)[4]
        set_window_opacity(1.0 if expand else desired_opacity())
        if animate and cw > 0 and (cx, cy, cw, ch) != (tx, ty, tw, th):
            steps = 10
            for i in range(1, steps + 1):
                t = 1 - (1 - i / steps) ** 3          # ease-out cubic
                _apply_rect(hwnd, cx + (tx - cx) * t, cy + (ty - cy) * t,
                            cw + (tw - cw) * t, ch + (th - ch) * t, cr + (tr - cr) * t)
                time.sleep(0.011)
        _apply_rect(hwnd, tx, ty, tw, th, tr)


# ----------------------------------------------------------------------------
# UI state sync
# ----------------------------------------------------------------------------
def push_ui():
    win = STATE.get("win")
    if not win:
        return
    set_window_opacity(desired_opacity())
    now = time.time()
    payload = json.dumps({
        "expanded": STATE["expanded"], "mode": STATE["mode"], "pill_text": STATE["pill_text"],
        "status_title": STATE["status_title"], "subtitle": STATE["subtitle"],
        "provider": get_active_model_label() if get_groq_key() else "PASTE GSK_ KEY IN WAR ROOM",
        "latency_ms": STATE["latency_ms"], "route": STATE["route"], "mic_ok": STATE["mic_ok"],
        "uptime": int(now - STATE["started"]),
        "agents": {k: {"status": v["status"], "task": v["task"], "runs": v["runs"], "last_ms": v["last_ms"]}
                   for k, v in STATE["agents"].items()},
        "logs": STATE["logs"][-30:],
    })
    with _ui_lock:
        try:
            win.evaluate_js(f"window.syncStateFromPython&&window.syncStateFromPython({payload});")
        except Exception:
            pass


def add_log(tag: str, msg: str):
    STATE["logs"].append(f"[{time.strftime('%H:%M:%S')}] [{tag}] {msg}")
    del STATE["logs"][:-40]


def set_agent(name: str, status: str, task: str = ""):
    a = STATE["agents"].get(name)
    if a:
        a["status"], a["ts"] = status, time.time()
        if task:
            a["task"] = task[:52]


def update_agent_cb(dept: str, status: str, task: str, latency_ms: int = 0, provider: str = ""):
    if dept in STATE["agents"]:
        a = STATE["agents"][dept]
        if status == "EXECUTING":
            a["runs"] += 1
            STATE["route"] = f"AERO > {dept} :: {task[:46]}"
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
    STATE["mode"] = mode
    if title:
        STATE["status_title"] = title
    if subtitle:
        STATE["subtitle"] = subtitle
    if pill:
        STATE["pill_text"] = pill
    push_ui()


def switch_to_standby():
    STATE["interrupt"].set()
    STATE["listening"] = False
    set_agent("AERO", "STANDBY", "Wake-word passive mode")
    add_log("SYSTEM", "Standby (Alt+S).")
    set_mode("STANDBY", "STANDBY // SAY 'HEY AERO' OR ALT+A", "Listening passively for the wake word",
             "STANDBY  //  SAY 'HEY AERO' OR ALT+A")
    threading.Thread(target=play_ui_chime, args=(False,), daemon=True).start()


def switch_to_live_listen():
    STATE["interrupt"].set()          # barge-in over any speech
    STATE["listening"] = True
    set_agent("AERO", "LISTENING", "Live continuous conversation")
    add_log("SYSTEM", "Live listening (Alt+A).")
    set_mode("LISTENING", "LIVE // SPEAK FREELY", "Hands-free. Alt+S or 'go to standby' to stop",
             "LIVE  //  SPEAK FREELY")
    threading.Thread(target=play_ui_chime, args=(True,), daemon=True).start()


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


def _sapi_speak(text: str):
    safe = text.replace("'", " ")
    p = subprocess.Popen(["powershell", "-NoProfile", "-Command",
                          f"Add-Type -AssemblyName System.Speech;(New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak('{safe}')"],
                         creationflags=0x08000000)
    while p.poll() is None:
        if STATE["interrupt"].is_set():
            p.kill()
            return
        time.sleep(0.05)


def speak_sync(text: str):
    if not text:
        return
    if not UTT_Q.empty():                   # a barge-in utterance is already waiting: skip the old reply
        if STATE["mode"] == "THINKING":
            set_mode("LISTENING" if STATE["listening"] else "STANDBY")
        return
    import pygame
    if not pygame.mixer.get_init():
        pygame.mixer.init()
    clean = re.sub(r"[*#`_]", "", text).strip()
    STATE["interrupt"].clear()
    STATE["speaking"] = True
    set_agent("AERO", "SPEAKING", clean)
    add_log("AERO", clean)
    set_mode("SPEAKING", "AERO // SPEAKING", clean, f"AERO  //  {clean[:36]}")

    q: "queue.Queue[str | None]" = queue.Queue()

    def producer():
        try:
            for s in _split_sentences(clean):
                if STATE["interrupt"].is_set():
                    break
                q.put(_synth(s))
        except Exception as e:
            log_comms("TTS_ERR", str(e))
            q.put("__SAPI__")
        q.put(None)

    threading.Thread(target=producer, daemon=True).start()
    try:
        while True:
            path = q.get()
            if path is None:
                break
            if path == "__SAPI__":
                _sapi_speak(clean)
                break
            if STATE["interrupt"].is_set():
                _rm(path)
                continue
            try:
                pygame.mixer.music.load(path)
                pygame.mixer.music.play()
                while pygame.mixer.music.get_busy():
                    if STATE["interrupt"].is_set():
                        pygame.mixer.music.stop()
                        break
                    time.sleep(0.02)
                pygame.mixer.music.unload()
            finally:
                _rm(path)
    finally:
        STATE["speaking"] = False
        LAST_SPOKEN.update(text=clean, end=time.time())
        if ENGINE:
            ENGINE.mute_until = time.time() + 0.3       # ignore the speaker tail
        if STATE["listening"]:
            set_agent("AERO", "LISTENING", "Live continuous conversation")
            set_mode("LISTENING", "LIVE // SPEAK FREELY", "", "LIVE  //  SPEAK FREELY")
        else:
            set_agent("AERO", "STANDBY", "Wake-word passive mode")
            set_mode("STANDBY", "STANDBY // SAY 'HEY AERO' OR ALT+A", "", "STANDBY  //  SAY 'HEY AERO' OR ALT+A")


def _rm(path: str):
    try:
        os.remove(path)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# Turn handling
# ----------------------------------------------------------------------------
_STOP_WORDS = {"stop", "stop talking", "be quiet", "quiet", "cancel", "shut up", "enough"}


def execute_turn(heard: str):
    low = heard.lower().strip(" .,!?")
    if low in _STOP_WORDS:
        STATE["interrupt"].set()
        return
    if any(k in low for k in ("go to standby", "enter standby", "standby mode", "go to sleep", "stop listening")) or low == "standby":
        speak_sync("Standing by, sir.")
        switch_to_standby()
        return
    EXPAND_TRIGGERS = (
        "expand war room", "open war room", "show war room", "expand aero", "open glass deck",
        "expand deck", "open deck", "show deck", "expand the deck", "open the deck", "show the deck",
        "war room", "deck", "expand yourself", "open island", "expand island", "expand dynamic island",
        "tech button", "deck button", "show warroom", "open warroom", "expand warroom"
    )
    COLLAPSE_TRIGGERS = (
        "minimize war room", "collapse war room", "island mode", "close war room", "minimize deck",
        "collapse deck", "close deck", "minimize the deck", "collapse the deck", "back to island",
        "collapse aero", "island", "close the deck"
    )
    if any(k in low for k in EXPAND_TRIGGERS):
        apply_win32_geometry(True)
        push_ui()
        speak_sync("War room expanded, sir.")
        return
    if any(k in low for k in COLLAPSE_TRIGGERS):
        apply_win32_geometry(False)
        push_ui()
        speak_sync("Back to the island, sir.")
        return
    if any(k in low for k in ("shutdown aero", "shut down aero", "kill aero", "terminate aero")):
        speak_sync("Powering down, sir.")
        hard_kill_aero()

    set_agent("AERO", "THINKING", heard)
    add_log("DEVANG", heard)
    set_mode("THINKING", "ANALYZING...", f'You: "{heard}"', f"THINKING  //  {heard[:30]}")
    reply = process_directive(heard, update_agent_cb, collapse_for_action_cb)
    speak_sync(reply)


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


def is_hallucination(text: str, segments=None) -> bool:
    n = _norm(text)
    if not n or n in _HALLUCINATIONS:
        return True
    words = n.split()
    if len(words) >= 4 and len(set(words)) <= max(1, len(words) // 4):   # "aero aero aero aero ..."
        return True
    if segments:
        if all(s.get("no_speech_prob", 0) > 0.6 and s.get("avg_logprob", 0) < -0.8 for s in segments):
            return True
        if any(s.get("compression_ratio", 0) > 2.4 for s in segments):
            return True
    if LAST_SPOKEN["text"] and time.time() - LAST_SPOKEN["end"] < 5:      # our own TTS leaking into the mic
        sim = difflib.SequenceMatcher(None, n, _norm(LAST_SPOKEN["text"])).ratio()
        if sim > 0.6 or (len(n) > 12 and n in _norm(LAST_SPOKEN["text"])):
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
        try:
            r = _http.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {key}"},
                files={"file": ("speech.wav", wav, "audio/wav")},
                # Deliberately NO "prompt": priming Whisper with names made it echo them on silence.
                data={"model": pick_stt_model(), "language": "en", "temperature": "0",
                      "response_format": "verbose_json"},
                timeout=6)
            if r.status_code == 200:
                j = r.json()
                txt = (j.get("text") or "").strip()
                return None if is_hallucination(txt, j.get("segments")) else txt
            log_comms("STT_WARN", f"HTTP {r.status_code}: {r.text[:100]}")
        except Exception as e:
            log_comms("STT_ERR", str(e))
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
        execute_turn(heard)
        return
    ok, rest = find_wake(heard)
    if not ok:
        return                                         # standby: ignore everything but the wake word
    log_comms("WAKE_WORD", heard)
    switch_to_live_listen()
    if len(rest.split()) >= 2:
        execute_turn(rest)


def worker_loop():
    while True:
        kind, payload = UTT_Q.get()
        try:
            if kind == "text":
                execute_turn(str(payload))
            else:
                pcm, rate = payload
                handle_audio(pcm, rate)
        except Exception as e:
            log_comms("TURN_ERR", f"{type(e).__name__}: {e}")
            add_log("ERROR", str(e)[:90])
            if STATE["mode"] in ("THINKING", "SPEAKING"):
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
    END_SILENCE = 20            # 600 ms of silence ends it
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
                if n > 15 and starts >= (self.BARGE_FRAMES if speaking else self.START_FRAMES):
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
    STATE["interrupt"].set()
    add_log("VOICE", "Barge-in detected.")


# ----------------------------------------------------------------------------
# Hotkeys: RegisterHotKey (instant, consumed) with GetAsyncKeyState fallback
# ----------------------------------------------------------------------------
def hotkey_thread():
    u = ctypes.windll.user32
    MOD_ALT, MOD_NOREPEAT, WM_HOTKEY = 0x1, 0x4000, 0x0312
    acts = {1: (0x41, switch_to_live_listen), 2: (0x53, switch_to_standby), 3: (0x51, hard_kill_aero)}
    ok = all(u.RegisterHotKey(None, i, MOD_ALT | MOD_NOREPEAT, vk) for i, (vk, _) in acts.items())
    if not ok:                              # another app owns a combo: fall back to polling
        for i in acts:
            u.UnregisterHotKey(None, i)
        return poll_hotkeys()
    msg = wintypes.MSG()
    while u.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
        if msg.message == WM_HOTKEY and msg.wParam in acts:
            fn = acts[msg.wParam][1]
            if fn is hard_kill_aero:
                fn()
            threading.Thread(target=fn, daemon=True).start()


def poll_hotkeys():
    u = ctypes.windll.user32
    down = lambda vk: bool(u.GetAsyncKeyState(vk) & 0x8000)
    prev = {"a": False, "s": False}
    while True:
        try:
            if down(0x12):
                if down(0x51):
                    hard_kill_aero()
                for name, vk, fn in (("a", 0x41, switch_to_live_listen), ("s", 0x53, switch_to_standby)):
                    cur = down(vk)
                    if cur and not prev[name]:
                        threading.Thread(target=fn, daemon=True).start()
                    prev[name] = cur
            else:
                prev["a"] = prev["s"] = False
        except Exception:
            pass
        time.sleep(0.01)


# ----------------------------------------------------------------------------
# UI bridge + housekeeping
# ----------------------------------------------------------------------------
class AeroJsApi:
    def set_expanded(self, expand):
        apply_win32_geometry(bool(expand))
        push_ui()

    def activate_listening(self):
        switch_to_live_listen()

    def enter_standby(self):
        switch_to_standby()

    def submit_text(self, text):
        if str(text).strip():
            submit_utterance(("text", str(text).strip()))

    def save_key(self, key_str):
        save_groq_key(str(key_str))
        add_log("SYSTEM", "Groq API key saved.")
        push_ui()

    def kill_aero(self):
        hard_kill_aero()


def ui_pump():
    """20 Hz mic level for the avatar, 1 Hz full telemetry, agents fall back to IDLE after 6 s."""
    tick = 0
    while True:
        time.sleep(0.05)
        tick += 1
        win = STATE.get("win")
        if not win:
            continue
        try:
            lvl = STATE["level"] if STATE["mode"] != "STANDBY" or STATE["listening"] else STATE["level"] * 0.5
            with _ui_lock:
                win.evaluate_js(f"window.setLevel&&window.setLevel({lvl:.3f});")
        except Exception:
            pass
        if tick % 20 == 0:
            now = time.time()
            for name, a in STATE["agents"].items():
                if name != "AERO" and a["status"] in ("DONE", "ONLINE", "ERROR") and now - a["ts"] > 6:
                    a["status"] = "IDLE"
            push_ui()


def on_window_ready(start_live: bool):
    for _ in range(60):
        if find_process_hwnd():
            break
        time.sleep(0.1)
    apply_win32_geometry(False, animate=False)
    push_ui()
    if start_live:
        switch_to_live_listen()


def main():
    global ENGINE
    if not IS_WIN:
        print("Aero OS targets Windows 11 (Win32, UIAutomation, WebView2).")
        return 1
    if not acquire_instance_lock():
        print("Another Aero instance holds the lock; exiting.")
        return 1
    import webview

    k = get_dpi_scale()
    u = ctypes.windll.user32
    iw, ih = int(490 * k), int(48 * k)
    api = AeroJsApi()
    win = webview.create_window(
        WINDOW_TITLE, url=os.path.join(BASE_DIR, "ui.html"), js_api=api,
        width=iw, height=ih, x=(u.GetSystemMetrics(0) - iw) // 2, y=int(12 * k),
        min_size=(150, 32), frameless=True, on_top=True, easy_drag=False, background_color="#05080f")
    STATE["win"] = win

    ENGINE = VoiceEngine(lambda item: submit_utterance(("audio", item)),
                         lambda: STATE["speaking"], _on_barge_in, _on_level)
    for fn in (hotkey_thread, worker_loop, ui_pump, ENGINE.run):
        threading.Thread(target=fn, daemon=True).start()

    start_live = "--live" in sys.argv
    webview.start(lambda: on_window_ready(start_live), debug=False)
    hard_kill_aero()
    return 0


if __name__ == "__main__":
    sys.exit(main())
