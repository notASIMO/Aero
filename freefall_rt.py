"""
freefall_rt.py - Real-Time Multimodal Screen Ring, Early STT & UIA/Vision Execution Engine.

Adapts architectural components from Freefall (github.com/walidboulanouar/freefall, MIT License)
for Windows 11 inside Aero OS:
- FrameRing + ChangeGate: continuous background screenshot change gating (0ms screen reads).
- EarlyTranscriber: starts speculative speech-to-text during short breath pauses before VAD ends.
- Generic UIA + Vision Grounder: resolves any on-screen control or active composer dynamically
  without site-specific hardcoding, working on Groq or Gemini.
- StreamingSpeechPipeliner: non-blocking token-to-clause speech splitter for live SSE responses.
"""

from __future__ import annotations

import array
import asyncio
import base64
import collections
import io
import json
import math
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from PIL import Image, ImageChops, ImageStat

IS_WIN = sys.platform == "win32"


# ---------------------------------------------------------------------------
# 1. Freefall FrameRing + ChangeGate (continuous zero-wait screen perception)
# ---------------------------------------------------------------------------
_THUMB_SIZE = (96, 60)


def _thumbnail(img: Image.Image) -> Image.Image:
    return img.convert("L").resize(_THUMB_SIZE, Image.Resampling.BILINEAR)


def _diff_score(a: Optional[Image.Image], b: Image.Image) -> float:
    if a is None:
        return 255.0
    return float(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])


@dataclass
class LiveFrame:
    jpeg: bytes
    b64: str
    width: int
    height: int
    screen_w: int
    screen_h: int
    t: float
    seq: int
    changed: bool = True


class ChangeGate:
    """Keep a frame when visually distinct from last kept frame or past heartbeat."""

    def __init__(self, threshold: float = 1.6, heartbeat_s: float = 3.0):
        self.threshold = threshold
        self.heartbeat_s = heartbeat_s
        self.last_thumb: Optional[Image.Image] = None
        self.last_kept_t: Optional[float] = None
        self._lock = threading.Lock()

    def check(self, img: Image.Image, now: float) -> tuple[bool, bool, float]:
        th = _thumbnail(img)
        with self._lock:
            score = _diff_score(self.last_thumb, th)
            changed = score >= self.threshold
            heartbeat = self.last_kept_t is None or (now - self.last_kept_t) >= self.heartbeat_s
            keep = changed or heartbeat
            if keep:
                self.last_thumb = th
                self.last_kept_t = now
            return keep, changed, score


class FrameRing:
    """Thread-safe ring buffer of recent live screen captures with change waiting."""

    def __init__(self, maxlen: int = 8):
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._frames: collections.deque[LiveFrame] = collections.deque(maxlen=max(2, maxlen))
        self._seq = 0

    def push(self, frame: LiveFrame) -> LiveFrame:
        with self._cv:
            self._seq += 1
            frame.seq = self._seq
            self._frames.append(frame)
            self._cv.notify_all()
            return frame

    def newest(
        self,
        max_age_s: Optional[float] = None,
        min_t: Optional[float] = None,
    ) -> Optional[LiveFrame]:
        with self._lock:
            if not self._frames:
                return None
            f = self._frames[-1]
            if max_age_s is not None and (time.monotonic() - f.t) > max_age_s:
                return None
            if min_t is not None and f.t < min_t:
                return None
            return f

    def wait_for(self, pred: Callable[[LiveFrame], bool], timeout: float = 1.2) -> Optional[LiveFrame]:
        deadline = time.monotonic() + max(0.05, timeout)
        with self._cv:
            while True:
                if self._frames:
                    newest = self._frames[-1]
                    if pred(newest):
                        return newest
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                self._cv.wait(timeout=min(0.15, rem))


class ScreenCapturePump:
    """Adaptive background screen capture feeding FrameRing (fast during bursts, light when idle)."""

    def __init__(
        self,
        ring: FrameRing,
        max_width: int = 1280,
        idle_interval_s: float = 1.4,
        burst_interval_s: float = 0.25,
    ):
        self.ring = ring
        self.max_width = max_width
        self.idle_interval_s = idle_interval_s
        self.burst_interval_s = burst_interval_s
        self.gate = ChangeGate(threshold=1.5, heartbeat_s=3.5)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._burst_until = 0.0
        self._active = True
        self._last_origin: tuple[int, int] = (0, 0)
        self._thread: Optional[threading.Thread] = None

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        if self._active:
            self._wake.set()

    def trigger_burst(self, seconds: float = 2.0) -> None:
        self._burst_until = max(self._burst_until, time.monotonic() + max(0.2, seconds))
        self._wake.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="freefall-screen-ring")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def capture_once(self, force: bool = True) -> Optional[LiveFrame]:
        try:
            import mss

            with mss.mss() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                self._last_origin = (int(mon.get("left", 0)), int(mon.get("top", 0)))
                raw = sct.grab(mon)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        except Exception:
            return None

        orig_w, orig_h = img.size
        now = time.monotonic()
        keep, changed, _ = self.gate.check(img, now)
        if not keep and not force:
            return None

        if orig_w > self.max_width:
            ratio = self.max_width / float(orig_w)
            resized = img.resize((self.max_width, max(1, int(orig_h * ratio))), Image.Resampling.BILINEAR)
        else:
            resized = img
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=76, optimize=False)
        jpg = buf.getvalue()
        b64 = base64.b64encode(jpg).decode("ascii")
        frame = LiveFrame(
            jpeg=jpg,
            b64=b64,
            width=resized.width,
            height=resized.height,
            screen_w=orig_w,
            screen_h=orig_h,
            t=now,
            seq=0,
            changed=changed,
        )
        return self.ring.push(frame)

    def _run(self) -> None:
        while not self._stop.is_set():
            in_burst = time.monotonic() < self._burst_until
            if self._active or in_burst or self.ring.newest() is None:
                self.capture_once(force=(self.ring.newest() is None))
                gap = self.burst_interval_s if in_burst else self.idle_interval_s
            else:
                # Idle in STANDBY: pause periodic captures until reactivated or burst requested
                gap = 4.0
            self._wake.wait(timeout=gap)
            self._wake.clear()


_GLOBAL_RING: Optional[FrameRing] = None
_GLOBAL_PUMP: Optional[ScreenCapturePump] = None
_RING_LOCK = threading.Lock()


def ensure_screen_ring_started() -> FrameRing:
    """Start the shared Freefall FrameRing pump once and return it."""
    global _GLOBAL_RING, _GLOBAL_PUMP
    with _RING_LOCK:
        if _GLOBAL_RING is None:
            _GLOBAL_RING = FrameRing(maxlen=8)
        if _GLOBAL_PUMP is None:
            _GLOBAL_PUMP = ScreenCapturePump(_GLOBAL_RING)
            _GLOBAL_PUMP.start()
        return _GLOBAL_RING


def set_screen_capture_active(active: bool) -> None:
    if _GLOBAL_PUMP is not None:
        _GLOBAL_PUMP.set_active(active)


def get_primary_capture_origin() -> tuple[int, int]:
    if _GLOBAL_PUMP is not None:
        return _GLOBAL_PUMP._last_origin
    return (0, 0)


def trigger_screen_burst(seconds: float = 2.0) -> None:
    if _GLOBAL_PUMP is not None:
        _GLOBAL_PUMP.trigger_burst(seconds)


def get_fresh_screen_b64(
    max_age_s: float = 0.8,
    max_width: int = 1280,
    min_t: Optional[float] = None,
) -> tuple[str, int, int]:
    """Return latest screen capture in ~0ms from FrameRing if fresh, else capture live."""
    ring = _GLOBAL_RING
    if ring is not None:
        f = ring.newest(max_age_s=max_age_s, min_t=min_t)
        if f is not None and f.screen_w > 0:
            return f.b64, f.screen_w, f.screen_h
    if _GLOBAL_PUMP is not None:
        f = _GLOBAL_PUMP.capture_once(force=True)
        if f is not None and (min_t is None or f.t >= min_t):
            return f.b64, f.screen_w, f.screen_h
    import tools
    return tools.capture_screen_b64(max_width=max_width)


# ---------------------------------------------------------------------------
# 2. Freefall EarlyTranscriber (speculative mid-pause Whisper STT)
# ---------------------------------------------------------------------------
def _rms_int16(pcm: bytes) -> float:
    a = array.array("h")
    n = len(pcm) - (len(pcm) % 2)
    if n <= 0:
        return 0.0
    a.frombytes(pcm[:n])
    if not a:
        return 0.0
    return math.sqrt(sum(x * x for x in a) / len(a))


class EarlyTranscriber:
    """Watches streaming mic frames and starts STT during brief pauses before utterance end.

    Adapted from Freefall `audio/early.py` (MIT): runs STT in a background worker thread once
    speech pauses >= `pause_ms`, discarding cleanly if the speaker resumes talking.
    """

    def __init__(
        self,
        transcribe_fn: Callable[[bytes, int], Optional[str]],
        rate: int = 16000,
        pause_ms: int = 240,
        noise_floor: float = 300.0,
        condition_fn: Optional[Callable[[bytes], Optional[bytes]]] = None,
    ):
        self.transcribe_fn = transcribe_fn
        self.rate = int(rate)
        self.pause_ms = int(pause_ms)
        self.noise_floor = float(noise_floor)
        self.condition_fn = condition_fn

        self._heard = False
        self._silent_samples = 0
        self._snap_bytes = 0
        self._valid = False
        self._pause_attempted = False
        self._gen = 0
        self._lock = threading.Lock()
        self._done_ev: Optional[threading.Event] = None
        self._result: Optional[str] = None
        self._running = False
        self.started_count = 0
        self.used_count = 0
        self.discarded_count = 0

    def reset(self) -> None:
        with self._lock:
            self._gen += 1
            self._heard = False
            self._silent_samples = 0
            self._snap_bytes = 0
            self._valid = False
            self._pause_attempted = False
            self._done_ev = None
            self._result = None
            self._running = False

    def feed(self, frame_pcm: bytes, loud: bool, get_audio_so_far: Callable[[], bytes]) -> None:
        samples = len(frame_pcm) // 2
        if loud:
            self._heard = True
            self._silent_samples = 0
            self._pause_attempted = False
            with self._lock:
                self._gen += 1
                if self._valid:
                    self._valid = False
                    self.discarded_count += 1
            return

        if not self._heard or self._pause_attempted:
            return

        self._silent_samples += samples
        silent_ms = (self._silent_samples * 1000.0) / max(1, self.rate)
        if silent_ms >= self.pause_ms:
            with self._lock:
                already = self._valid or self._running
            if not already:
                self._pause_attempted = True
                pcm_snap = get_audio_so_far()
                if len(pcm_snap) >= self.rate:  # >= 0.5s of audio
                    if self.condition_fn is not None:
                        cond = self.condition_fn(pcm_snap)
                        if not cond:
                            return
                        pcm_snap = cond
                    self._start_worker(pcm_snap)

    def _start_worker(self, pcm_snap: bytes) -> None:
        ev = threading.Event()
        with self._lock:
            my_gen = self._gen
            self._snap_bytes = len(pcm_snap)
            self._valid = True
            self._done_ev = ev
            self._result = None
            self._running = True
            self.started_count += 1

        def _work():
            txt: Optional[str] = None
            try:
                txt = self.transcribe_fn(pcm_snap, self.rate)
            except Exception:
                txt = None
            with self._lock:
                if self._done_ev is ev and self._gen == my_gen:
                    self._result = (txt or "").strip() or None
                    self._running = False
            ev.set()

        threading.Thread(target=_work, daemon=True, name="freefall-early-stt").start()

    def take(self, wait_s: float = 1.8) -> Optional[str]:
        with self._lock:
            valid = self._valid
            ev = self._done_ev
        if not valid or ev is None:
            return None
        timeout = max(0.0, float(wait_s))
        if not ev.wait(timeout=timeout):
            if timeout > 0.0:
                with self._lock:
                    if self._done_ev is ev:
                        self._valid = False
            return None
        with self._lock:
            if not self._valid or self._done_ev is not ev:
                return None
            self._valid = False
            txt = self._result
        if txt:
            self.used_count += 1
        return txt


# ---------------------------------------------------------------------------
# 3. Freefall Incremental Line Parser & Generic Visual Grounding
# ---------------------------------------------------------------------------
_LINE_VERB_RE = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+|`+)?([A-Za-z_]+)\b")
_REF_TARGET_RE = re.compile(r'@(?:"([^"]+)"|\'([^\']+)\')')

ORDINALS_MAP = {
    "first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
    "fourth": 4, "4th": 4, "fifth": 5, "5th": 5, "last": -1,
}
_STOP_WORDS_UI = {
    "the", "a", "an", "on", "in", "of", "to", "at", "for", "please",
    "button", "field", "box", "input", "link", "tab", "item", "menu",
}


def resolve_uia_target(description: str, max_items: int = 120) -> Optional[dict]:
    """Resolve an arbitrary UI element description via live Windows UIA tree (zero site hardcoding)."""
    import tools

    desc = (description or "").strip()
    if not desc:
        return None
    tw, elems = tools.collect_ui_elements(max_items=max_items)
    if not elems:
        return None

    low_tokens = [w for w in re.findall(r"[a-z0-9]+", desc.lower()) if w not in _STOP_WORDS_UI]
    ordinal = next((ORDINALS_MAP[t] for t in low_tokens if t in ORDINALS_MAP), None)
    content = [t for t in low_tokens if t not in ORDINALS_MAP]
    query_str = " ".join(content) or desc

    scored: list[tuple[float, dict]] = []
    for e in elems:
        nm = str(e.get("name") or "")
        if not nm:
            continue
        sc = tools.title_score(query_str, nm)
        if query_str.lower() in nm.lower():
            sc = max(sc, 0.85)
        ct = str(e.get("type") or "").lower()
        if any(rw in desc.lower() for rw in ("box", "field", "input", "search")) and "edit" in ct:
            sc += 0.22
        if any(rw in desc.lower() for rw in ("button", "click", "press")) and "button" in ct:
            sc += 0.15
        if sc >= 0.48:
            scored.append((min(1.2, sc), e))

    if not scored:
        return None
    scored.sort(key=lambda pair: (-pair[0], len(pair[1].get("name", ""))))
    if ordinal is not None:
        idx = len(scored) - 1 if ordinal == -1 else min(len(scored) - 1, max(0, ordinal - 1))
        chosen = scored[idx][1]
    else:
        chosen = scored[0][1]
    rect = chosen.get("rect")
    if not rect or len(rect) != 4:
        return None
    return {
        "x": (int(rect[0]) + int(rect[2])) // 2,
        "y": (int(rect[1]) + int(rect[3])) // 2,
        "rect": rect,
        "name": chosen.get("name", ""),
        "type": chosen.get("type", ""),
        "ctrl": chosen.get("ctrl"),
        "via": "uia",
    }


def resolve_vision_target(description: str, exclusion_rects: Optional[list] = None) -> Optional[dict]:
    """Fallback visual element grounder using latest FrameRing screenshot + active vision model."""
    import brain
    import computer_use

    b64, sw, sh = get_fresh_screen_b64(max_age_s=1.0)
    if not b64:
        return None

    excl_note = f" Never pick coordinates inside Aero exclusion rects {exclusion_rects}." if exclusion_rects else ""
    prompt = (
        f"Locate the center of UI element: {description!r}.{excl_note}\n"
        f"Reply strictly as JSON: {{\"x\": <0..999 int>, \"y\": <0..999 int>, \"label\": \"short name\"}} "
        f"or {{\"found\": false}} if not visible."
    )
    ans = ""
    gem_key = brain.get_gemini_key()
    groq_key = brain.get_groq_key()
    if groq_key:
        vis_models = brain._pick_vision_models(groq_key)
        for model in vis_models:
            try:
                import requests
                r = requests.post(
                    f"{brain.GROQ_BASE}/chat/completions",
                    headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": [{
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                            ],
                        }],
                        "temperature": 0.0,
                        "max_tokens": 120,
                    },
                    timeout=8,
                )
                if r.status_code == 200:
                    ans = r.json()["choices"][0]["message"].get("content") or ""
                    if ans:
                        break
                if r.status_code in (403, 404):
                    brain.MODELS.ban(model, 3600)
                    brain.MODELS.invalidate()
                elif r.status_code == 429:
                    brain.MODELS.ban(model, 45)
            except Exception:
                ans = ""
    if not ans and gem_key:
        ans = brain._gemini_vision_answer(prompt, b64, gem_key)

    m = re.search(r"\{[^{}]+\}", ans)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        if data.get("found") is False or "x" not in data or "y" not in data:
            return None
        gx, gy = float(data["x"]), float(data["y"])
        ox, oy = get_primary_capture_origin()
        px, py = computer_use.denormalize_point(gx, gy, max(1, sw), max(1, sh))
        px += ox
        py += oy
        if exclusion_rects and computer_use.is_point_in_exclusion(px, py, exclusion_rects):
            return None
        return {
            "x": px,
            "y": py,
            "rect": [px - 16, py - 12, px + 16, py + 12],
            "name": str(data.get("label") or description)[:48],
            "type": "VisionElement",
            "via": "vision",
        }
    except Exception:
        return None


def resolve_target_smart(description: str) -> Optional[dict]:
    """Freefall-style UIA-first -> Vision-fallback element grounder."""
    hit = resolve_uia_target(description)
    if hit is not None:
        return hit
    import computer_use
    excls = computer_use.get_aero_exclusion_rects()
    return resolve_vision_target(description, exclusion_rects=excls)


# ---------------------------------------------------------------------------
# 4. Realtime Speech/Action Stream Coordinator
# ---------------------------------------------------------------------------
class StreamingSpeechPipeliner:
    """Buffers streaming tokens into spoken clauses and triggers callbacks without blocking execution."""

    _CLAUSE_END_RE = re.compile(r"((?:\.(?!\d)(?=\s|$)|[!?]+(?:\s|$)|[,;:\u2014]+\s+(?=.{12,})))")

    def __init__(self, on_clause: Callable[[str], None], min_chars: int = 18):
        self.on_clause = on_clause
        self.min_chars = min_chars
        self._buf = ""
        self._emitted_any = False

    def feed(self, token: str) -> None:
        if not token:
            return
        self._buf += token
        pos = 0
        while True:
            m = self._CLAUSE_END_RE.search(self._buf, pos)
            if not m:
                break
            cut = m.end()
            chunk = self._buf[:cut].strip()
            if len(chunk) < self.min_chars and m.group(1).strip().startswith((",", ";", ":")):
                # Keep tiny comma fragments attached, but keep scanning ahead for later clause boundaries
                pos = cut
                continue
            self._buf = self._buf[cut:]
            pos = 0
            if chunk:
                self._emitted_any = True
                self.on_clause(chunk)

    def flush(self) -> None:
        rem = self._buf.strip()
        self._buf = ""
        if rem:
            self._emitted_any = True
            self.on_clause(rem)
