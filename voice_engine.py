"""Ultra-low-latency streaming TTS engine for Aero OS (Miss Minutes, Jarvis, Ultron, and Edge/WinRT/SAPI).

Uses in-memory Piper ONNX synthesis streamed directly to sounddevice as int16 PCM
(zero disk MP3 writes) with ~20ms barge-in polling, human spoken-text normalization,
and exact first-frame `on_audio_start` synchronization.
"""

from __future__ import annotations

import asyncio
import glob
import io
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from typing import Callable, Optional

import numpy as np

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TTS_CACHE_DIR = os.path.join(BASE_DIR, ".tts_cache")
POWERSHELL_EXE = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
CREATE_NO_WINDOW = 0x08000000

DEFAULT_PERSONA = "miss_minutes"
EDGE_VOICE = "en-US-EmmaNeural"
EDGE_RATE = "+10%"
EDGE_PITCH = "+14Hz"
_EDGE_PROFILES = {
    "miss_minutes": ("en-US-EmmaNeural", "+10%", "+14Hz"),
    "jarvis": ("en-GB-OliverNeural", "+18%", "-10Hz"),
    "ultron": ("en-US-GuyNeural", "+6%", "-18Hz"),
    "edge": ("en-US-EmmaNeural", "+10%", "+14Hz"),
    "oliver": ("en-GB-OliverNeural", "+18%", "-10Hz"),
}

_VALID_PERSONAS = {"miss_minutes", "jarvis", "ultron", "edge", "oliver"}
_MISS_MINUTES_CANDIDATES = (
    "en_US-amy-medium.onnx",
    "en_US-kristin-medium.onnx",
    "en_US-lessac-high.onnx",
    "en_GB-jarvis-high.onnx",
)
_JARVIS_CANDIDATES = ("en_GB-jarvis-high.onnx", "en_GB-alan-low.onnx")
_ULTRON_CANDIDATES = ("en_US-ryan-low.onnx", "en_US-ryan-medium.onnx", "en_GB-jarvis-high.onnx")

_persona_lock = threading.Lock()
_active_persona: str = DEFAULT_PERSONA

_model_lock = threading.Lock()
_voice_cache: dict[str, object] = {}
_warm_started = False


def _normalize_persona(persona: Optional[str]) -> str:
    p = (persona or "").strip().lower().replace("-", "_").replace(" ", "_")
    if p in _VALID_PERSONAS:
        return p
    if p in ("missminutes", "minutes", "tva", "loki", "default", "miss"):
        return "miss_minutes"
    if p in ("baritone", "dark", "robot"):
        return "ultron"
    if p in ("british",):
        return "jarvis"
    return DEFAULT_PERSONA


def get_persona() -> str:
    """Return the currently configured TTS persona ('jarvis', 'ultron', 'edge', or 'oliver')."""
    with _persona_lock:
        return _active_persona


def set_persona(persona: str) -> str:
    """Set the active TTS persona and asynchronously warm up its model if needed."""
    global _active_persona
    chosen = _normalize_persona(persona)
    with _persona_lock:
        _active_persona = chosen
    if chosen in ("miss_minutes", "jarvis", "ultron"):
        warm_up(blocking=False)
    return chosen


def _find_model_path(candidates: tuple[str, ...]) -> Optional[str]:
    """Dynamically locate the first matching ONNX voice model under BASE_DIR/.tts_cache."""
    if not os.path.isdir(TTS_CACHE_DIR):
        return None
    all_onnx = glob.glob(os.path.join(TTS_CACHE_DIR, "**", "*.onnx"), recursive=True)
    if not all_onnx:
        return None
    by_name = {os.path.basename(p).lower(): p for p in all_onnx}
    for name in candidates:
        hit = by_name.get(name.lower())
        if hit and os.path.isfile(hit):
            return hit
    return all_onnx[0]


def _resolve_model_for_persona(persona: str) -> Optional[str]:
    if persona == "ultron":
        return _find_model_path(_ULTRON_CANDIDATES)
    if persona == "jarvis":
        return _find_model_path(_JARVIS_CANDIDATES)
    return _find_model_path(_MISS_MINUTES_CANDIDATES)


def _load_piper_voice(model_path: str):
    """Load and cache a PiperVoice instance thread-safely."""
    with _model_lock:
        cached = _voice_cache.get(model_path)
        if cached is not None:
            return cached
        from piper_tts import PiperVoice
        voice = PiperVoice.load(model_path)
        _voice_cache[model_path] = voice
        return voice


ULTRON_LENGTH_SCALE = 0.90
JARVIS_LENGTH_SCALE = 1.0 / 1.06
MISS_MINUTES_LENGTH_SCALE = 0.89


def _warm_worker(persona: str) -> None:
    try:
        if persona in ("edge", "oliver"):
            return
        model_path = _resolve_model_for_persona(persona)
        if not model_path:
            return
        voice = _load_piper_voice(model_path)
        from piper_tts import SynthesisConfig
        scale = (
            MISS_MINUTES_LENGTH_SCALE if persona == "miss_minutes"
            else (JARVIS_LENGTH_SCALE if persona == "jarvis" else ULTRON_LENGTH_SCALE)
        )
        cfg = SynthesisConfig(length_scale=scale)
        for _ in voice.synthesize("ok", cfg):
            break
    except Exception:
        pass


def warm_up(blocking: bool = False) -> None:
    """Pre-load and warm the active PiperVoice model asynchronously (or blocking if requested)."""
    global _warm_started
    _warm_started = True
    persona = get_persona()
    if blocking:
        _warm_worker(persona)
        return
    t = threading.Thread(target=_warm_worker, args=(persona,), daemon=True, name="voice-warmup")
    t.start()


_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.I)
_SCHEMELESS_URL_RE = re.compile(
    r"\b(?:www\.[a-z0-9-]+(?:\.[a-z]{2,})+|(?:[a-z0-9-]+\.)+(?:com|org|net|io|ai|dev|edu|gov|co|in|app|gg))(?:/[^\s<>\"'\)\]]*)?",
    re.I,
)
_WIN_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\|\\\\[^\s\\]+\\)(?:[^\r\n\\/:*?\"<>|]+\\)*[^\s\\/:*?\"<>|\r\n,;\)\]]+"
)
_POSIX_PATH_RE = re.compile(r"(?<!\w)/(?:[\w.\-]+/)+[^\s<>\"'\)\],;]+")
_HOTKEY_RE = re.compile(r"\b(?:ctrl|control|alt|shift|win|cmd)(?:\s*\+\s*[a-z0-9_]+)+", re.I)
_SNAKE_ID_RE = re.compile(r"\b([a-z]{2,}(?:_[a-z0-9]{2,})+)\b")
_VER_RE = re.compile(r"\bv(\d+)\.(\d+)(?:\.(\d+))?\b", re.I)
_MS_UNIT_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*ms\b", re.I)
_HUD_SEP_RE = re.compile(r"\s*(?://+|::|\||->|=>)\s*")


def humanize_for_speech(text: str) -> str:
    """Convert screen dumps, paths, URLs, hotkeys, and snake_case into natural conversational speech."""
    s = str(text or "")
    if not s.strip():
        return ""
    s = s.replace("\u202f", " ").replace("\u00a0", " ").replace("\u2014", ", ").replace("\u2013", ", ")
    # Markdown links [Label](url) -> Label
    s = _MD_LINK_RE.sub(r"\1", s)
    # Strip markdown formatting markers first while preserving underscores until paths/snake_case finish
    s = re.sub(r"[*#`~]", "", s)

    # Full URLs -> readable domain only (preserve trailing sentence punctuation)
    def _url_sub(m: re.Match) -> str:
        full = m.group(0)
        raw = full.rstrip(".,;:!?")
        trail = full[len(raw):]
        host = re.sub(r"^https?://(?:www\.)?", "", raw, flags=re.I).split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        return (host.replace(".", " dot ") if host else "that link") + trail

    s = _URL_RE.sub(_url_sub, s)

    # Windows paths (supports spaces/parens like Program Files (x86) + UNC shares) -> readable filename
    def _win_path_sub(m: re.Match) -> str:
        full = m.group(0)
        raw = full.rstrip(".,;:!?")
        trail = full[len(raw):]
        base = raw.rsplit("\\", 1)[-1] or "that file"
        return base.replace(".", " dot ").replace("_", " ") + trail

    s = _WIN_PATH_RE.sub(_win_path_sub, s)

    # POSIX paths -> readable filename (preserve trailing punctuation)
    def _posix_path_sub(m: re.Match) -> str:
        full = m.group(0)
        raw = full.rstrip(".,;:!?")
        trail = full[len(raw):]
        base = raw.rsplit("/", 1)[-1] or "file"
        return base.replace(".", " dot ").replace("_", " ") + trail

    s = _POSIX_PATH_RE.sub(_posix_path_sub, s)

    # Schemeless domains/URLs (e.g., github.com/user/repo, www.youtube.com/watch)
    def _domain_sub(m: re.Match) -> str:
        full = m.group(0)
        raw = full.rstrip(".,;:!?")
        trail = full[len(raw):]
        host = re.sub(r"^www\.", "", raw, flags=re.I).split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        return (host.replace(".", " dot ") if host else raw) + trail

    s = _SCHEMELESS_URL_RE.sub(_domain_sub, s)

    # Hotkeys: Ctrl+Alt+T -> Control Alt T (without swallowing trailing whitespace)
    def _hk_sub(m: re.Match) -> str:
        parts = [p.strip() for p in m.group(0).split("+") if p.strip()]
        spoken = []
        for p in parts:
            pl = p.lower()
            spoken.append("Control" if pl in ("ctrl", "control") else ("Windows" if pl in ("win", "cmd") else p.capitalize()))
        return " ".join(spoken)

    s = _HOTKEY_RE.sub(_hk_sub, s)

    # snake_case tool/symbol names -> natural spaced words BEFORE removing standalone markdown _italics_
    s = _SNAKE_ID_RE.sub(lambda m: m.group(1).replace("_", " "), s)
    s = re.sub(r"(?:^|(?<=\s))_+|_+(?=$|[\s.,;:!?])", "", s)
    s = s.replace("_", " ")

    # Version tags: v9.2 -> version 9 point 2
    s = _VER_RE.sub(lambda m: f"version {m.group(1)} point {m.group(2)}" + (f" point {m.group(3)}" if m.group(3) else ""), s)
    # Units / symbols
    s = _MS_UNIT_RE.sub(r"\1 milliseconds", s)
    s = re.sub(r"(\d+)\s*%", r"\1 percent", s)
    s = s.replace("&", " and ")
    # HUD chrome separators -> natural pause comma
    s = _HUD_SEP_RE.sub(", ", s)
    # Clean stray brackets/control chars while preserving speech punctuation and contractions
    s = re.sub(r"[\[\]{}<>|\\^]", " ", s)
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", " ", s)
    s = re.sub(r",\s*,+", ", ", s)
    s = re.sub(r"\s+([,.;!?])", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Ensure final punctuation so prosody finishes cleanly
    if s and s[-1] not in ".!?":
        s += "."
    return s


def _clean_text(text: str) -> str:
    return humanize_for_speech(text)


def _split_clauses(text: str, already_clean: bool = False) -> list[str]:
    """Split text into short natural clauses for low time-to-first-audio streaming."""
    clean = str(text or "").strip() if already_clean else _clean_text(text)
    if not clean:
        return []
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()]
    clauses: list[str] = []
    for sent in sentences:
        if len(sent) > 72:
            sub = [p.strip() for p in re.split(r"(?<=[,;:])\s+|\s+(?:—|--)\s+", sent) if p.strip()]
            clauses.extend(sub or [sent])
        else:
            clauses.append(sent)

    merged: list[str] = []
    for c in clauses:
        if merged and len(merged[-1]) < 18:
            merged[-1] = f"{merged[-1]} {c}".strip()
        else:
            merged.append(c)
    return merged or [clean]


class MissMinutesDspProcessor:
    """Stateful bright warm vocal processor giving Miss Minutes her lively cheerful clock-mascot timbre."""

    def __init__(self, sample_rate: int, pitch_factor: float = 1.07):
        self.sample_rate = max(8000, int(sample_rate))
        self.pitch_factor = pitch_factor
        self._prev_sample = 0.0

    def process(self, audio_float: np.ndarray) -> np.ndarray:
        x = np.asarray(audio_float, dtype=np.float32)
        if x.size < 16:
            return x
        # Gentle smooth pitch lift (1.07x) + crisp warm vocal presence without ringing
        out_len = max(1, int(round(x.size / self.pitch_factor)))
        src_idx = np.linspace(0.0, float(x.size - 1), out_len, dtype=np.float32)
        pitched = np.interp(src_idx, np.arange(x.size, dtype=np.float32), x).astype(np.float32)
        # Subtle first-order presence emphasis (de-muffles medium model slightly)
        prev = np.empty_like(pitched)
        prev[0] = self._prev_sample
        prev[1:] = pitched[:-1]
        self._prev_sample = float(pitched[-1])
        bright = pitched + 0.14 * (pitched - prev)
        return np.clip(bright * 0.96, -1.0, 1.0).astype(np.float32)


class UltronDspProcessor:
    """Stateful baritone + 6ms metallic comb processor avoiding chunk boundary clicks and pumping."""

    def __init__(self, sample_rate: int, pitch_factor: float = 0.85, delay_ms: float = 6.0, feedback: float = 0.22):
        self.sample_rate = max(8000, int(sample_rate))
        self.pitch_factor = pitch_factor
        self.delay = max(1, int(round(self.sample_rate * (delay_ms / 1000.0))))
        self.feedback = feedback
        self._tail_len = self.delay * 4
        self._prev_pitched = np.zeros(0, dtype=np.float32)

    def process(self, audio_float: np.ndarray) -> np.ndarray:
        x = np.asarray(audio_float, dtype=np.float32)
        if x.size < 16:
            return x

        out_len = max(1, int(round(x.size / self.pitch_factor)))
        src_idx = np.linspace(0.0, float(x.size - 1), out_len, dtype=np.float32)
        pitched = np.interp(src_idx, np.arange(x.size, dtype=np.float32), x).astype(np.float32)

        # Carry previous pitched tail across chunks for continuous comb delay without boundary clicks
        buf = np.concatenate([self._prev_pitched, pitched]) if self._prev_pitched.size else pitched
        comb = buf.copy()
        for k in range(1, 5):
            shift = self.delay * k
            if shift >= comb.size:
                break
            comb[shift:] += (self.feedback ** k) * buf[:-shift]

        out = comb[self._prev_pitched.size:]
        self._prev_pitched = buf[-self._tail_len:].copy()

        # Uniform fixed gain + soft saturation (zero per-chunk AGC pumping)
        driven = out * 0.78
        sat = np.tanh(driven * 1.15) / np.tanh(1.15)
        return np.clip(sat, -1.0, 1.0).astype(np.float32)

    def flush_tail(self) -> np.ndarray:
        if not self._prev_pitched.size:
            return np.zeros(0, dtype=np.float32)
        zeros = np.zeros(self._tail_len, dtype=np.float32)
        buf = np.concatenate([self._prev_pitched, zeros])
        comb = buf.copy()
        for k in range(1, 5):
            shift = self.delay * k
            if shift >= comb.size:
                break
            comb[shift:] += (self.feedback ** k) * buf[:-shift]
        out = comb[self._prev_pitched.size:]
        fade = np.linspace(1.0, 0.0, out.size, dtype=np.float32)
        out = out * fade
        self._prev_pitched = np.zeros(0, dtype=np.float32)
        sat = np.tanh((out * 0.78) * 1.15) / np.tanh(1.15)
        return np.clip(sat, -1.0, 1.0).astype(np.float32)


def _apply_ultron_dsp(audio_float: np.ndarray, sample_rate: int) -> np.ndarray:
    """Apply clean baritone pitch shift (~0.85x) and +6ms metallic comb resonance with soft saturation."""
    return UltronDspProcessor(sample_rate).process(audio_float)


def _q_put_interruptible(
    q: "queue.Queue[tuple[str, object]]",
    item: tuple[str, object],
    stop_event: threading.Event,
    cleanup_path: Optional[str] = None,
) -> bool:
    """Put item into a bounded queue with timeout polling so producers never deadlock on interrupt."""
    while not stop_event.is_set():
        try:
            q.put(item, timeout=0.05)
            return True
        except queue.Full:
            continue
    if cleanup_path:
        try:
            os.remove(cleanup_path)
        except Exception:
            pass
    return False


def _drain_queue(q: "queue.Queue[tuple[str, object]]") -> None:
    while True:
        try:
            kind, payload = q.get_nowait()
            if kind == "file" and payload:
                try:
                    os.remove(str(payload))
                except Exception:
                    pass
        except queue.Empty:
            break


def _float_to_int16(audio_float: np.ndarray) -> np.ndarray:
    scaled = np.clip(audio_float * 32767.0, -32767.0, 32767.0)
    return scaled.astype(np.int16)


_LAST_AUDIO_ROUTE_LOG = ""
_WIN_EP_LOCK = threading.Lock()
_WIN_EP_CACHE: dict = {"eps": [], "ts": 0.0}


def _list_win_render_endpoints(force: bool = False) -> list[dict]:
    """Query active Windows multimedia render endpoints with volume & mute state via COM."""
    if sys.platform != "win32":
        return []
    now = time.monotonic()
    with _WIN_EP_LOCK:
        if not force and _WIN_EP_CACHE["eps"] and (now - _WIN_EP_CACHE["ts"]) < 2.5:
            return [dict(x) for x in _WIN_EP_CACHE["eps"]]

    eps: list[dict] = []
    com_inited = False
    try:
        import ctypes
        from ctypes import POINTER, byref, c_float, c_int, c_uint, wintypes
        import comtypes
        from comtypes import CLSCTX_ALL, COMMETHOD, CoCreateInstance, GUID, IUnknown

        class _PROPERTYKEY(ctypes.Structure):
            _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]

        class _PROPVARIANT(ctypes.Structure):
            _fields_ = [
                ("vt", wintypes.USHORT),
                ("wReserved1", wintypes.USHORT),
                ("wReserved2", wintypes.USHORT),
                ("wReserved3", wintypes.USHORT),
                ("pwszVal", wintypes.LPWSTR),
                ("pad", ctypes.c_uint64),
            ]

        class _IPropertyStore(IUnknown):
            _iid_ = GUID("{886d8eeb-8cf2-4446-8d02-cdba1dbdcf99}")
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, "GetCount", (["out"], POINTER(wintypes.DWORD), "cProps")),
                COMMETHOD([], ctypes.HRESULT, "GetAt", (["in"], wintypes.DWORD, "iProp"), (["out"], POINTER(_PROPERTYKEY), "pkey")),
                COMMETHOD([], ctypes.HRESULT, "GetValue", (["in"], POINTER(_PROPERTYKEY), "key"), (["out"], POINTER(_PROPVARIANT), "pv")),
            ]

        class _IAudioEndpointVolume(IUnknown):
            _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, "RegisterControlChangeNotify", (["in"], ctypes.c_void_p, "pNotify")),
                COMMETHOD([], ctypes.HRESULT, "UnregisterControlChangeNotify", (["in"], ctypes.c_void_p, "pNotify")),
                COMMETHOD([], ctypes.HRESULT, "GetChannelCount", (["out"], POINTER(c_uint), "pnChannelCount")),
                COMMETHOD([], ctypes.HRESULT, "SetMasterVolumeLevel", (["in"], c_float, "fLevelDB"), (["in"], POINTER(GUID), "pguidEventContext")),
                COMMETHOD([], ctypes.HRESULT, "SetMasterVolumeLevelScalar", (["in"], c_float, "fLevel"), (["in"], POINTER(GUID), "pguidEventContext")),
                COMMETHOD([], ctypes.HRESULT, "GetMasterVolumeLevel", (["out"], POINTER(c_float), "pfLevelDB")),
                COMMETHOD([], ctypes.HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "pfLevel")),
                COMMETHOD([], ctypes.HRESULT, "SetChannelVolumeLevel", (["in"], c_uint, "nChannel"), (["in"], c_float, "fLevelDB"), (["in"], POINTER(GUID), "pguidEventContext")),
                COMMETHOD([], ctypes.HRESULT, "SetChannelVolumeLevelScalar", (["in"], c_uint, "nChannel"), (["in"], c_float, "fLevel"), (["in"], POINTER(GUID), "pguidEventContext")),
                COMMETHOD([], ctypes.HRESULT, "GetChannelVolumeLevel", (["in"], c_uint, "nChannel"), (["out"], POINTER(c_float), "pfLevelDB")),
                COMMETHOD([], ctypes.HRESULT, "GetChannelVolumeLevelScalar", (["in"], c_uint, "nChannel"), (["out"], POINTER(c_float), "pfLevel")),
                COMMETHOD([], ctypes.HRESULT, "SetMute", (["in"], wintypes.BOOL, "bMute"), (["in"], POINTER(GUID), "pguidEventContext")),
                COMMETHOD([], ctypes.HRESULT, "GetMute", (["out"], POINTER(wintypes.BOOL), "pbMute")),
            ]

        class _IMMDevice(IUnknown):
            _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], wintypes.DWORD, "dwClsCtx"), (["in"], ctypes.c_void_p, "pActivationParams"), (["out"], POINTER(POINTER(IUnknown)), "ppInterface")),
                COMMETHOD([], ctypes.HRESULT, "OpenPropertyStore", (["in"], wintypes.DWORD, "stgmAccess"), (["out"], POINTER(POINTER(_IPropertyStore)), "ppProperties")),
                COMMETHOD([], ctypes.HRESULT, "GetId", (["out"], POINTER(wintypes.LPWSTR), "ppstrId")),
                COMMETHOD([], ctypes.HRESULT, "GetState", (["out"], POINTER(wintypes.DWORD), "pdwState")),
            ]

        class _IMMDeviceCollection(IUnknown):
            _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, "GetCount", (["out"], POINTER(c_uint), "pcDevices")),
                COMMETHOD([], ctypes.HRESULT, "Item", (["in"], c_uint, "nDevice"), (["out"], POINTER(POINTER(_IMMDevice)), "ppDevice")),
            ]

        class _IMMDeviceEnumerator(IUnknown):
            _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, "EnumAudioEndpoints", (["in"], c_int, "dataFlow"), (["in"], wintypes.DWORD, "dwStateMask"), (["out"], POINTER(POINTER(_IMMDeviceCollection)), "ppDevices")),
                COMMETHOD([], ctypes.HRESULT, "GetDefaultAudioEndpoint", (["in"], c_int, "dataFlow"), (["in"], c_int, "role"), (["out"], POINTER(POINTER(_IMMDevice)), "ppEndpoint")),
            ]

        clsid = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
        pkey = _PROPERTYKEY(GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 14)

        try:
            hr = ctypes.OleDLL("ole32").CoInitializeEx(None, 0)
            com_inited = hr in (0, 1)
        except Exception:
            com_inited = False

        en = CoCreateInstance(clsid, _IMMDeviceEnumerator)
        def_id = ""
        try:
            def_dev = en.GetDefaultAudioEndpoint(0, 0)  # eRender, eConsole
            def_id = str(def_dev.GetId() or "")
        except Exception:
            def_id = ""

        col = en.EnumAudioEndpoints(0, 1)  # eRender, DEVICE_STATE_ACTIVE
        cnt = col.GetCount()
        ole32 = ctypes.OleDLL("ole32")
        for i in range(cnt):
            dev = col.Item(i)
            did = str(dev.GetId() or "")
            ps = dev.OpenPropertyStore(0)
            pv = ps.GetValue(byref(pkey))
            name = str(pv.pwszVal or "").strip()
            try:
                ole32.PropVariantClear(byref(pv))
            except Exception:
                pass
            vol_unk = dev.Activate(byref(_IAudioEndpointVolume._iid_), CLSCTX_ALL, None)
            vol_iface = vol_unk.QueryInterface(_IAudioEndpointVolume)
            lvl = float(vol_iface.GetMasterVolumeLevelScalar())
            muted = bool(vol_iface.GetMute())
            if name:
                eps.append({
                    "name": name,
                    "default": bool(did and def_id and did == def_id),
                    "vol": lvl,
                    "mute": muted,
                })
        with _WIN_EP_LOCK:
            _WIN_EP_CACHE["eps"] = [dict(x) for x in eps]
            _WIN_EP_CACHE["ts"] = time.monotonic()
    except Exception:
        pass
    finally:
        if com_inited:
            try:
                ctypes.OleDLL("ole32").CoUninitialize()
            except Exception:
                pass
    return eps


def _adapt_output_pcm(arr: np.ndarray, src_sr: int, dst_sr: int, dst_ch: int) -> np.ndarray:
    """Convert int16 PCM array cleanly across channel counts and sample rates."""
    if arr.ndim == 1:
        out = arr.reshape(-1, 1)
    else:
        out = arr
    if src_sr != dst_sr and out.shape[0] > 1:
        n_out = max(1, int(round(out.shape[0] * float(dst_sr) / float(src_sr))))
        x_old = np.linspace(0.0, 1.0, num=out.shape[0], endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False)
        cols = [np.interp(x_new, x_old, out[:, c].astype(np.float32)) for c in range(out.shape[1])]
        out = np.clip(np.stack(cols, axis=1), -32767, 32767).astype(np.int16)
    if out.shape[1] == 1 and dst_ch >= 2:
        out = np.repeat(out, dst_ch, axis=1)
    elif out.shape[1] > dst_ch:
        out = out[:, :dst_ch]
    return np.ascontiguousarray(out, dtype=np.int16)


_EDGE_MIXER_DEV: Optional[str] = None


def _pick_preferred_output_name() -> tuple[str, str]:
    """Resolve the active unmuted Windows audio output device name and routing reason."""
    forced = os.environ.get("AERO_SPEAKER_DEVICE", "").strip().lower()
    if forced:
        return forced, ""
    eps = _list_win_render_endpoints()
    if not eps:
        return "", ""
    def_ep = next((e for e in eps if e["default"]), None)
    unmuted = [e for e in eps if not e["mute"] and e["vol"] > 0.02]
    if def_ep and not def_ep["mute"] and def_ep["vol"] > 0.02:
        dlow = def_ep["name"].lower()
        # If default is Bluetooth Hands-Free, prefer stereo A2DP Headphones when also active & unmuted
        if "hands-free" in dlow:
            base_tok = dlow.split("(")[1].split("hands-free")[0].strip() if "(" in dlow else ""
            a2dp = next(
                (e for e in unmuted if "headphones" in e["name"].lower() and (not base_tok or base_tok in e["name"].lower())),
                None,
            )
            return (a2dp["name"] if a2dp else def_ep["name"]), ""
        return def_ep["name"], ""
    if unmuted:
        # Default endpoint is muted or zero volume -> route to active unmuted speaker/headphones!
        def _ep_rank(e):
            nl = e["name"].lower()
            spk = 2 if ("speaker" in nl or "realtek" in nl) else (1 if "headphones" in nl else 0)
            return (spk, e["vol"])
        picked_ep = max(unmuted, key=_ep_rank)
        reason = f"default {def_ep['name']!r} muted={def_ep['mute']} vol={def_ep['vol']:.0%}" if def_ep else ""
        return picked_ep["name"], reason
    return "", ""


def _pick_target_output_device(sd, req_sr: int, req_ch: int) -> tuple[Optional[int], int, int]:
    """Select an active unmuted Windows audio output device compatible with sounddevice."""
    global _LAST_AUDIO_ROUTE_LOG
    target_name, reason = _pick_preferred_output_name()
    if not target_name:
        return None, int(req_sr), int(req_ch)

    t_low = target_name.lower()
    t_prefix = t_low[:26]
    try:
        devs = sd.query_devices()
    except Exception:
        return None, int(req_sr), int(req_ch)

    cands = []
    for idx, d in enumerate(devs):
        max_out = int(d.get("max_output_channels", 0) or 0)
        if max_out <= 0:
            continue
        nl = str(d.get("name", "") or "").lower()
        if t_low in nl or nl in t_low or (len(t_prefix) >= 10 and t_prefix in nl):
            try:
                ha = str(sd.query_hostapis(d["hostapi"])["name"]).lower()
            except Exception:
                ha = ""
            if "wdm-ks" in ha:
                continue
            ha_rank = 3 if "mme" in ha else (2 if "directsound" in ha else 1)
            cands.append((ha_rank, idx, d))

    cands.sort(key=lambda item: (-item[0], item[1]))
    for _rank, idx, d in cands:
        max_out = int(d.get("max_output_channels", 1) or 1)
        ch_try = min(max_out, max(1, int(req_ch)))
        try:
            sd.check_output_settings(device=idx, samplerate=int(req_sr), channels=ch_try)
            note = f"route={d['name']!r} ({reason})" if reason else ""
            if note and note != _LAST_AUDIO_ROUTE_LOG:
                _LAST_AUDIO_ROUTE_LOG = note
            return idx, int(req_sr), ch_try
        except Exception:
            dev_sr = int(round(float(d.get("default_samplerate") or 48000)))
            for ch_fb in (min(2, max_out), 1):
                try:
                    sd.check_output_settings(device=idx, samplerate=dev_sr, channels=ch_fb)
                    note = f"route={d['name']!r}@{dev_sr}Hz ({reason})" if reason else ""
                    if note and note != _LAST_AUDIO_ROUTE_LOG:
                        _LAST_AUDIO_ROUTE_LOG = note
                    return idx, dev_sr, ch_fb
                except Exception:
                    continue
    return None, int(req_sr), int(req_ch)


def _stream_pcm_blocks(
    pcm_iter,
    interrupt_event: threading.Event,
    on_audio_start: Optional[Callable[[], None]] = None,
) -> bool:
    """Stream (sample_rate, int16_array) items via sounddevice with 20ms interrupt polling & active unmuted routing."""
    import sounddevice as sd

    started = False
    was_aborted = False
    stream = None
    src_sr = 0
    out_dev: Optional[int] = None
    out_sr = 0
    out_ch = 1
    block_frames = 0

    try:
        for sr, pcm in pcm_iter:
            if interrupt_event.is_set():
                if stream is not None and not was_aborted:
                    try:
                        stream.abort()
                        was_aborted = True
                    except Exception:
                        pass
                return started

            if pcm is None or len(pcm) == 0:
                continue

            arr = np.asarray(pcm, dtype=np.int16)
            if arr.ndim == 1:
                arr = arr.reshape(-1, 1)

            if stream is None or int(sr) != src_sr:
                if stream is not None:
                    try:
                        stream.stop()
                        stream.close()
                    except Exception:
                        pass
                src_sr = int(sr)
                out_dev, out_sr, out_ch = _pick_target_output_device(sd, src_sr, arr.shape[1])
                block_frames = max(1, int(out_sr * 0.02))
                try:
                    open_kw: dict = {
                        "samplerate": out_sr,
                        "channels": out_ch,
                        "dtype": "int16",
                        "blocksize": block_frames,
                    }
                    if out_dev is not None:
                        open_kw["device"] = out_dev
                    stream = sd.OutputStream(**open_kw)
                    stream.start()
                except Exception:
                    # Reinitialize PortAudio once in case an audio endpoint hot-plugged
                    try:
                        sd._terminate()
                        sd._initialize()
                    except Exception:
                        pass
                    out_dev, out_sr, out_ch = _pick_target_output_device(sd, src_sr, arr.shape[1])
                    block_frames = max(1, int(out_sr * 0.02))
                    open_kw = {
                        "samplerate": out_sr,
                        "channels": out_ch,
                        "dtype": "int16",
                        "blocksize": block_frames,
                    }
                    if out_dev is not None:
                        open_kw["device"] = out_dev
                    stream = sd.OutputStream(**open_kw)
                    stream.start()

            if src_sr != out_sr or arr.shape[1] != out_ch:
                arr = _adapt_output_pcm(arr, src_sr, out_sr, out_ch)

            total = arr.shape[0]
            pos = 0
            while pos < total:
                if interrupt_event.is_set():
                    if not was_aborted:
                        try:
                            stream.abort()
                            was_aborted = True
                        except Exception:
                            pass
                    return started

                end = min(total, pos + block_frames)
                frame = np.ascontiguousarray(arr[pos:end])
                if not started:
                    started = True
                    if on_audio_start is not None:
                        try:
                            on_audio_start()
                        except Exception:
                            pass
                stream.write(frame)
                pos = end

        return started
    finally:
        if stream is not None:
            try:
                if interrupt_event.is_set():
                    if not was_aborted:
                        stream.abort()
                else:
                    stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass


def _speak_piper(
    text: str,
    persona: str,
    interrupt_event: threading.Event,
    on_audio_start: Optional[Callable[[], None]] = None,
) -> bool:
    model_path = _resolve_model_for_persona(persona)
    if not model_path:
        raise FileNotFoundError("No Piper ONNX voice model found in .tts_cache")

    voice = _load_piper_voice(model_path)
    from piper_tts import SynthesisConfig

    scale = (
        MISS_MINUTES_LENGTH_SCALE if persona == "miss_minutes"
        else (JARVIS_LENGTH_SCALE if persona == "jarvis" else ULTRON_LENGTH_SCALE)
    )
    syn_cfg = SynthesisConfig(length_scale=scale)
    clauses = _split_clauses(text)
    if not clauses:
        return False

    audio_q: "queue.Queue[tuple[str, object]]" = queue.Queue(maxsize=6)
    stop_prod = threading.Event()

    def _should_stop() -> bool:
        return interrupt_event.is_set() or stop_prod.is_set()

    class _StopFlag:
        def is_set(self) -> bool:
            return _should_stop()

    stop_proxy = _StopFlag()

    def _producer() -> None:
        dsp: Optional[UltronDspProcessor] = None
        mm_dsp: Optional[MissMinutesDspProcessor] = None
        last_sr = 0
        try:
            for clause in clauses:
                if _should_stop():
                    break
                for chunk in voice.synthesize(clause, syn_cfg):
                    if _should_stop():
                        break
                    sr = int(chunk.sample_rate)
                    last_sr = sr
                    if persona == "ultron":
                        if dsp is None or dsp.sample_rate != sr:
                            dsp = UltronDspProcessor(sr)
                        processed = dsp.process(chunk.audio_float_array)
                        pcm = _float_to_int16(processed)
                    elif persona == "miss_minutes":
                        # Only pitch-shift if using a non-female fallback model; native Amy/Kristin stays warm + bright
                        base_name = os.path.basename(model_path).lower()
                        pitch_k = 1.18 if ("jarvis" in base_name or "ryan" in base_name) else 1.05
                        if mm_dsp is None or mm_dsp.sample_rate != sr:
                            mm_dsp = MissMinutesDspProcessor(sr, pitch_factor=pitch_k)
                        processed = mm_dsp.process(chunk.audio_float_array)
                        pcm = _float_to_int16(processed)
                    else:
                        pcm = chunk.audio_int16_array
                    if not _q_put_interruptible(audio_q, ("pcm", (sr, pcm)), stop_proxy):  # type: ignore[arg-type]
                        return
            if persona == "ultron" and dsp is not None and not _should_stop() and last_sr:
                tail = dsp.flush_tail()
                if tail.size:
                    _q_put_interruptible(audio_q, ("pcm", (last_sr, _float_to_int16(tail))), stop_proxy)  # type: ignore[arg-type]
        except Exception as exc:
            _q_put_interruptible(audio_q, ("err", exc), stop_proxy)  # type: ignore[arg-type]
        finally:
            try:
                audio_q.put(("done", None), timeout=0.05)
            except queue.Full:
                pass

    prod = threading.Thread(target=_producer, daemon=True, name="piper-synth")
    prod.start()

    errors: list[Exception] = []

    def _iter_pcm():
        while True:
            if interrupt_event.is_set():
                break
            try:
                kind, payload = audio_q.get(timeout=0.025)
            except queue.Empty:
                continue
            if kind == "done":
                break
            if kind == "err":
                errors.append(payload)  # type: ignore[arg-type]
                break
            yield payload  # type: ignore[misc]

    try:
        spoke = _stream_pcm_blocks(_iter_pcm(), interrupt_event, on_audio_start=on_audio_start)
    finally:
        stop_prod.set()
        _drain_queue(audio_q)
        prod.join(timeout=0.5)
        _drain_queue(audio_q)

    if errors and not spoke:
        raise errors[0]
    return spoke


def _speak_edge_tts(
    text: str,
    interrupt_event: threading.Event,
    on_audio_start: Optional[Callable[[], None]] = None,
    persona: str = DEFAULT_PERSONA,
) -> bool:
    import edge_tts
    import pygame

    clean = _clean_text(text)
    if not clean:
        return False

    global _EDGE_MIXER_DEV
    if not pygame.mixer.get_init():
        pygame.mixer.init()
    try:
        pref_name, _ = _pick_preferred_output_name()
        if pref_name and sys.platform == "win32":
            import pygame._sdl2.audio as _sdl2a  # type: ignore[import-not-found]
            out_names = list(_sdl2a.get_audio_device_names(False) or [])
            p_low = pref_name.lower()
            p_pre = p_low[:26]
            matched_dev = next(
                (n for n in out_names if p_low in n.lower() or n.lower() in p_low or (len(p_pre) >= 10 and p_pre in n.lower())),
                None,
            )
            if matched_dev and matched_dev != _EDGE_MIXER_DEV:
                pygame.mixer.quit()
                pygame.mixer.init(devicename=matched_dev)
                _EDGE_MIXER_DEV = matched_dev
    except Exception:
        if not pygame.mixer.get_init():
            pygame.mixer.init()

    clauses = _split_clauses(clean)
    tmp_dir = tempfile.gettempdir()
    audio_q: "queue.Queue[tuple[str, object]]" = queue.Queue(maxsize=4)
    stop_prod = threading.Event()
    e_voice, e_rate, e_pitch = _EDGE_PROFILES.get(persona, (EDGE_VOICE, EDGE_RATE, EDGE_PITCH))

    class _StopFlag:
        def is_set(self) -> bool:
            return interrupt_event.is_set() or stop_prod.is_set()

    stop_proxy = _StopFlag()

    def _synth_one(sentence: str, idx: int) -> str:
        path = os.path.join(tmp_dir, f"aero_edge_{os.getpid()}_{threading.get_ident()}_{idx}_{int(time.time() * 1000)}.mp3")
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(
                edge_tts.Communicate(sentence, e_voice, rate=e_rate, pitch=e_pitch).save(path)
            )
        finally:
            loop.close()
        return path

    def _producer() -> None:
        try:
            for idx, clause in enumerate(clauses):
                if stop_proxy.is_set():
                    break
                mp3_path = _synth_one(clause, idx)
                if stop_proxy.is_set():
                    try:
                        os.remove(mp3_path)
                    except Exception:
                        pass
                    break
                if not _q_put_interruptible(audio_q, ("file", mp3_path), stop_proxy, cleanup_path=mp3_path):  # type: ignore[arg-type]
                    break
        except Exception as exc:
            _q_put_interruptible(audio_q, ("err", exc), stop_proxy)  # type: ignore[arg-type]
        finally:
            try:
                audio_q.put(("done", None), timeout=0.05)
            except queue.Full:
                pass

    prod = threading.Thread(target=_producer, daemon=True, name="edge-tts-synth")
    prod.start()

    started = False
    try:
        while True:
            if interrupt_event.is_set():
                break
            try:
                kind, payload = audio_q.get(timeout=0.025)
            except queue.Empty:
                continue
            if kind == "done":
                break
            if kind == "err":
                if not started:
                    raise payload  # type: ignore[misc]
                break
            path = str(payload)
            try:
                if interrupt_event.is_set():
                    continue
                pygame.mixer.music.load(path)
                if not started:
                    started = True
                    if on_audio_start is not None:
                        try:
                            on_audio_start()
                        except Exception:
                            pass
                pygame.mixer.music.play()
                while pygame.mixer.music.get_busy():
                    if interrupt_event.is_set():
                        pygame.mixer.music.stop()
                        break
                    time.sleep(0.02)
                try:
                    pygame.mixer.music.unload()
                except Exception:
                    pass
            finally:
                try:
                    os.remove(path)
                except Exception:
                    pass
    finally:
        stop_prod.set()
        _drain_queue(audio_q)
        prod.join(timeout=0.5)
        _drain_queue(audio_q)
    return started


def _speak_winrt(
    text: str,
    interrupt_event: threading.Event,
    on_audio_start: Optional[Callable[[], None]] = None,
) -> bool:
    if sys.platform != "win32":
        raise RuntimeError("WinRT SpeechSynthesizer is only supported on Windows")

    clean = _clean_text(text)
    if not clean:
        return False

    import ctypes
    import winsdk.windows.media.speechsynthesis as ss
    import winsdk.windows.storage.streams as st

    async def _synth_wav() -> bytes:
        synth = ss.SpeechSynthesizer()
        stream = await synth.synthesize_text_to_stream_async(clean)
        size = int(stream.size)
        reader = st.DataReader(stream.get_input_stream_at(0))
        await reader.load_async(size)
        buf = bytearray(size)
        reader.read_bytes(buf)
        return bytes(buf)

    com_inited = False
    try:
        try:
            ole32 = ctypes.OleDLL("ole32")
            hr = ole32.CoInitializeEx(None, 0)
            com_inited = hr in (0, 1)
        except Exception:
            com_inited = False
        loop = asyncio.new_event_loop()
        try:
            wav_bytes = loop.run_until_complete(_synth_wav())
        finally:
            loop.close()
    finally:
        if com_inited:
            try:
                ctypes.OleDLL("ole32").CoUninitialize()
            except Exception:
                pass

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        sr = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        frames = wf.readframes(wf.getnframes())

    if sampwidth != 2:
        raise ValueError(f"Unsupported WinRT sample width: {sampwidth}")

    pcm = np.frombuffer(frames, dtype=np.int16)
    if channels > 1:
        pcm = pcm.reshape(-1, channels)

    try:
        return _stream_pcm_blocks([(sr, pcm)], interrupt_event, on_audio_start=on_audio_start)
    except Exception:
        if interrupt_event.is_set():
            return False
        import winsound
        if on_audio_start is not None:
            try:
                on_audio_start()
            except Exception:
                pass
        winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)
        return True


def _speak_powershell(
    text: str,
    interrupt_event: threading.Event,
    on_audio_start: Optional[Callable[[], None]] = None,
) -> bool:
    clean = _clean_text(text)
    if not clean:
        return False
    if not os.path.exists(POWERSHELL_EXE):
        raise FileNotFoundError(f"PowerShell executable not found at {POWERSHELL_EXE}")

    ps_cmd = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$t = [Console]::In.ReadToEnd(); "
        "if ($t) { $s.Speak($t) }"
    )
    proc = subprocess.Popen(
        [POWERSHELL_EXE, "-NoProfile", "-Command", ps_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    try:
        if proc.stdin is not None:
            proc.stdin.write(clean.encode("utf-8"))
            proc.stdin.close()
    except Exception as exc:
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass
        raise RuntimeError(f"PowerShell TTS stdin failed: {exc}") from exc

    # Brief check that PowerShell didn't immediately crash before firing on_audio_start
    time.sleep(0.05)
    rc = proc.poll()
    if rc is not None:
        err_txt = ""
        try:
            err_txt = proc.stderr.read().decode("utf-8", errors="ignore").strip() if proc.stderr else ""
        except Exception:
            pass
        if rc != 0:
            raise RuntimeError(f"PowerShell TTS failed ({rc}): {err_txt}")
        if on_audio_start is not None:
            try:
                on_audio_start()
            except Exception:
                pass
        return True

    if on_audio_start is not None:
        try:
            on_audio_start()
        except Exception:
            pass

    while proc.poll() is None:
        if interrupt_event.is_set():
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
            return True
        time.sleep(0.02)

    if proc.returncode != 0:
        err_txt = ""
        try:
            err_txt = proc.stderr.read().decode("utf-8", errors="ignore").strip() if proc.stderr else ""
        except Exception:
            pass
        raise RuntimeError(f"PowerShell TTS exited {proc.returncode}: {err_txt}")
    return True


def speak_text(
    text: str,
    interrupt_event: Optional[threading.Event] = None,
    on_audio_start: Optional[Callable[[], None]] = None,
    on_error: Optional[Callable[[str], None]] = None,
    persona: Optional[str] = None,
) -> bool:
    """Speak text using the active persona with automatic low-latency fallbacks.

    Chain:
    - 'jarvis' / 'ultron': Piper ONNX -> edge-tts -> WinRT SpeechSynthesizer -> PowerShell SAPI
    - 'edge' / 'oliver':   edge-tts   -> Piper ONNX -> WinRT SpeechSynthesizer -> PowerShell SAPI
    """
    clean = _clean_text(text)
    if not clean:
        return False

    ev = interrupt_event if interrupt_event is not None else threading.Event()
    if ev.is_set():
        return False

    chosen = _normalize_persona(persona) if persona is not None else get_persona()

    if chosen in ("edge", "oliver"):
        chain = [
            ("edge_tts", lambda: _speak_edge_tts(clean, ev, on_audio_start=on_audio_start, persona=chosen)),
            ("piper", lambda: _speak_piper(clean, DEFAULT_PERSONA, ev, on_audio_start=on_audio_start)),
            ("winrt", lambda: _speak_winrt(clean, ev, on_audio_start=on_audio_start)),
            ("powershell", lambda: _speak_powershell(clean, ev, on_audio_start=on_audio_start)),
        ]
    else:
        chain = [
            ("piper", lambda: _speak_piper(clean, chosen, ev, on_audio_start=on_audio_start)),
            ("edge_tts", lambda: _speak_edge_tts(clean, ev, on_audio_start=on_audio_start, persona=chosen)),
            ("winrt", lambda: _speak_winrt(clean, ev, on_audio_start=on_audio_start)),
            ("powershell", lambda: _speak_powershell(clean, ev, on_audio_start=on_audio_start)),
        ]

    errors: list[str] = []
    for name, fn in chain:
        if ev.is_set():
            return False
        try:
            ok = fn()
            if ok:
                return True
            if ev.is_set():
                return False
        except Exception as exc:
            errors.append(f"{name}: {exc}")
            continue

    if errors and on_error is not None:
        try:
            on_error(" | ".join(errors))
        except Exception:
            pass
    return False
