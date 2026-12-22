"""Aero brain: Groq dispatcher with dynamic model discovery and native tool calling.

Design notes
- Model IDs are never trusted blindly. We ask GET /openai/v1/models which models
  this key can actually use, rank them by tool-calling quality, and quarantine any
  model that answers 404/403/decommissioned/429 so one dead ID can never take
  the assistant down.
- Tool use goes through Groq's native `tools` API. A greeting or a debugging
  question simply yields a plain assistant message (no tool_calls), so casual
  conversation cannot trigger a false tool call.
- If every tool-capable attempt fails, we still answer in plain chat (no tools)
  so the user always gets a spoken reply instead of an "API error".
"""
import os
import re
import json
import time
import threading
import requests

from tools import (
    execute_spotify_tool, execute_youtube_tool, execute_ui_click_tool,
    execute_os_tool, execute_subagent_tool, capture_screen_b64, summarize_ui_context,
    execute_screen_guide_tool, execute_app_tool, execute_file_tool,
    execute_web_tool, execute_notes_tool, execute_timer_tool, execute_system_info_tool,
    find_existing_open_target, activate_existing_open_target, launch_app as _launch_app,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
COMMS_LOG_FILE = os.path.join(BASE_DIR, "aero_comms_history.log")
GROQ_BASE = "https://api.groq.com/openai/v1"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"

# Preference order for tool-calling chat models. Only IDs that /models reports as
# available for this key are ever used; unknown extra chat models are appended last.
PREFERRED_CHAT_MODELS = (
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
    "qwen/qwen3-32b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "llama-3.1-8b-instant",
)
GEMINI_CHAT_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-flash-latest",
)
GEMINI_VISION_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-flash-latest",
)
NON_CHAT_MARKERS = ("whisper", "guard", "tts", "orpheus", "playai", "embed",
                    "safeguard", "compound", "prompt-guard")
PREFERRED_STT_MODELS = ("whisper-large-v3-turbo", "whisper-large-v3")

conversation_history: list[dict] = []
_history_lock = threading.Lock()
_history_gen = 0
last_turn_traces: list[dict] = []
_trace_lock = threading.Lock()
_trace_callbacks: list = []
_ORIG_EXECUTE_SUBAGENT = execute_subagent_tool
_ORIG_CAPTURE_SCREEN = capture_screen_b64
_ORIG_EXECUTE_APP = execute_app_tool
_ORIG_EXECUTE_WEB = execute_web_tool
_ORIG_EXECUTE_YT = execute_youtube_tool
_ORIG_EXECUTE_SPOTIFY = execute_spotify_tool

_open_choice_lock = threading.Lock()
_PENDING_OPEN_CHOICE: dict | None = None


# ----------------------------------------------------------------------------
# Logging / key handling
# ----------------------------------------------------------------------------
def log_comms(speaker: str, text: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(COMMS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] [{speaker}]: {text}\n")
    except Exception:
        pass


_KEY_RE = re.compile(r"(gsk_[A-Za-z0-9_\-]{20,})")
_GEMINI_KEY_RE = re.compile(r"(AIza[0-9A-Za-z_\-]{20,})")


def get_groq_key() -> str:
    k = os.environ.get("GROQ_API_KEY", "").strip()
    m = _KEY_RE.search(k)
    if m:
        return m.group(1)
    if os.path.exists(ENV_FILE):
        try:
            with open(ENV_FILE, "r", encoding="utf-8-sig", errors="ignore") as f:
                m2 = _KEY_RE.search(f.read())
            if m2:
                os.environ["GROQ_API_KEY"] = m2.group(1)
                return m2.group(1)
        except Exception:
            pass
    return ""


def get_gemini_key() -> str:
    """Read GEMINI_API_KEY from environment or .env without breaking tests."""
    k = os.environ.get("GEMINI_API_KEY", "").strip().strip("\"'")
    if k:
        return k
    if os.path.exists(ENV_FILE):
        try:
            with open(ENV_FILE, "r", encoding="utf-8-sig", errors="ignore") as f:
                raw = f.read()
            m_line = re.search(r"^\s*GEMINI_API_KEY\s*=\s*(.+?)\s*$", raw, re.M)
            if m_line:
                val = m_line.group(1).strip().strip("\"'")
                if val:
                    os.environ["GEMINI_API_KEY"] = val
                    return val
            m2 = _GEMINI_KEY_RE.search(raw)
            if m2:
                os.environ["GEMINI_API_KEY"] = m2.group(1)
                return m2.group(1)
        except Exception:
            pass
    return ""


def reset_conversation() -> None:
    """Clear persistent conversation history and turn traces for a new chat."""
    global _history_gen, _PENDING_OPEN_CHOICE
    with _history_lock:
        _history_gen += 1
        conversation_history.clear()
    with _trace_lock:
        last_turn_traces.clear()
    with _open_choice_lock:
        _PENDING_OPEN_CHOICE = None
    log_comms("SYSTEM", "Conversation history reset.")


def register_trace_callback(fn) -> None:
    """Register an optional callback(trace_dict) notified on each tool step."""
    if not callable(fn):
        return
    with _trace_lock:
        if fn not in _trace_callbacks:
            _trace_callbacks.append(fn)


def get_last_turn_traces() -> list[dict]:
    """Return a copy of the tool execution traces from the most recent turn."""
    with _trace_lock:
        return [dict(t) for t in last_turn_traces]


def save_groq_key(new_key: str):
    m = _KEY_RE.search(new_key.strip())
    if not m:
        return
    clean = m.group(1)
    os.environ["GROQ_API_KEY"] = clean
    lines = []
    if os.path.exists(ENV_FILE):
        try:
            with open(ENV_FILE, "r", encoding="utf-8-sig", errors="ignore") as f:
                lines = [
                    l.rstrip("\r\n")
                    for l in f
                    if not l.strip().startswith("GROQ_API_KEY") and not _KEY_RE.fullmatch(l.strip())
                ]
        except Exception:
            lines = []
    lines.append(f"GROQ_API_KEY={clean}")
    with open(ENV_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(l for l in lines if l.strip()) + "\n")
    MODELS.invalidate()


# ----------------------------------------------------------------------------
# Dynamic model registry
# ----------------------------------------------------------------------------
class ModelRegistry:
    TTL = 1800  # seconds between /models refreshes

    def __init__(self):
        self._lock = threading.Lock()
        self._all: list[str] = []
        self._fetched = 0.0
        self._banned: dict[str, float] = {}
        self._active_model = ""

    @property
    def active_model(self) -> str:
        with self._lock:
            return self._active_model

    @active_model.setter
    def active_model(self, value: str) -> None:
        with self._lock:
            self._active_model = str(value or "")

    def invalidate(self):
        with self._lock:
            self._fetched = 0.0

    def clear_bans(self):
        with self._lock:
            self._banned.clear()
            self._fetched = 0.0

    def refresh(self, key: str, force: bool = False):
        with self._lock:
            if not force and self._all and time.time() - self._fetched < self.TTL:
                return
        try:
            r = requests.get(f"{GROQ_BASE}/models",
                             headers={"Authorization": f"Bearer {key}"}, timeout=4)
            if r.status_code == 200:
                ids = []
                for m in r.json().get("data", []):
                    if m.get("active") is False:
                        continue
                    ids.append(str(m.get("id", "")))
                clean_ids = [i for i in ids if i]
                with self._lock:
                    self._all = clean_ids
                    self._fetched = time.time()
                log_comms("GROQ_MODELS", f"{len(clean_ids)} models visible to this key")
            else:
                log_comms("GROQ_WARN", f"/models -> HTTP {r.status_code}: {r.text[:100]}")
        except Exception as e:
            log_comms("GROQ_WARN", f"/models failed: {e}")

    def ban(self, model: str, seconds: float):
        with self._lock:
            self._banned[model] = time.time() + seconds
        log_comms("GROQ_BAN", f"{model} sidelined for {int(seconds)}s")

    def _usable(self, model: str) -> bool:
        with self._lock:
            return self._banned.get(model, 0) <= time.time()

    def chat_models(self, key: str) -> list[str]:
        self.refresh(key)
        with self._lock:
            if self._all:
                avail = [m for m in self._all if not any(x in m.lower() for x in NON_CHAT_MARKERS)]
                ranked = [m for m in PREFERRED_CHAT_MODELS if m in avail]
                extras = [m for m in avail if m not in ranked][:2]
                order = ranked + extras
            else:
                order = list(PREFERRED_CHAT_MODELS)  # listing failed: best effort
            usable = [m for m in order if self._banned.get(m, 0) <= time.time()]
            return usable or order[:1]

    def stt_candidates(self, key: str) -> list[str]:
        if key:
            self.refresh(key)
        with self._lock:
            now = time.time()
            if self._all:
                ranked = [m for m in PREFERRED_STT_MODELS if m in self._all]
                extras = [m for m in self._all if "whisper" in m.lower() and m not in ranked]
                order = ranked + extras
            else:
                order = list(PREFERRED_STT_MODELS)
            usable = [m for m in order if self._banned.get(m, 0) <= now]
            return usable or order[:1]

    def stt_model(self, key: str) -> str:
        cands = self.stt_candidates(key)
        return cands[0] if cands else PREFERRED_STT_MODELS[0]

    def report_stt_result(self, model: str, status_code: int, retry_after: float = 30.0) -> None:
        if not model:
            return
        if status_code == 200:
            with self._lock:
                self._banned.pop(model, None)
            return
        if status_code in (404, 403):
            self.ban(model, 3600)
            self.invalidate()
        elif status_code == 429:
            try:
                wait = float(retry_after or 30.0)
            except Exception:
                wait = 30.0
            self.ban(model, min(max(wait, 5.0), 180.0))
        elif status_code >= 500:
            self.ban(model, 20.0)

    def stt_all_rate_limited(self, key: str = "") -> bool:
        """Return True when every primary Groq STT model is currently cooled down (429/ban)."""
        with self._lock:
            now = time.time()
            cands = [m for m in PREFERRED_STT_MODELS if not self._all or m in self._all] or list(PREFERRED_STT_MODELS)
            return bool(cands) and all(self._banned.get(m, 0.0) > now for m in cands)

    def vision_models(self, key: str) -> list[str]:
        if not key:
            return []
        self.refresh(key)
        with self._lock:
            now = time.time()
            if self._all:
                known = [m for m in VISION_MODELS if m in self._all and self._banned.get(m, 0) <= now]
                extra = [
                    m for m in self._all
                    if ("vision" in m.lower() or "llama-4" in m.lower())
                    and m not in known
                    and self._banned.get(m, 0) <= now
                ]
                return known + extra
            # /models failed: skip blind Groq 404 probes when Gemini vision is available
            if get_gemini_key():
                return []
            return [m for m in VISION_MODELS if self._banned.get(m, 0) <= now]


MODELS = ModelRegistry()


def get_active_model_label() -> str:
    m = MODELS.active_model
    if not m:
        return "GROQ // AUTO"
    short = m.split("/")[-1].upper()
    prefix = "GEMINI" if "gemini" in m.lower() else "GROQ"
    return f"{prefix} // {short}"


def pick_stt_model() -> str:
    return MODELS.stt_model(get_groq_key())


def stt_candidates(key: str = "") -> list[str]:
    """Return ordered list of usable Groq Whisper STT models for failover rotation."""
    return MODELS.stt_candidates(key or get_groq_key())


def report_stt_result(model: str, status_code: int, retry_after: float = 30.0) -> None:
    """Record an STT HTTP status code so rate-limited/dead models rotate cleanly."""
    MODELS.report_stt_result(model, status_code, retry_after)


def stt_rate_limited() -> bool:
    """Return True while Groq Whisper models are sidelined on 429/ban cooldown."""
    return MODELS.stt_all_rate_limited(get_groq_key())


# ----------------------------------------------------------------------------
# Tool schemas (native function calling)
# ----------------------------------------------------------------------------
ORDINALS = ["first", "second", "third", "fourth", "fifth", "last"]

TOOLS = [
    {"type": "function", "function": {
        "name": "spotify",
        "description": "Control Spotify Web Player in the browser. Use ONLY when the user asks to play/open/skip music.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["open", "search_and_play", "play_visible_option", "pause", "next", "previous"]},
            "query": {"type": "string", "description": "Song/artist to search for. Empty when just opening or choosing from the current screen."},
            "ordinal": {"type": "string", "enum": ORDINALS, "description": "Which result: first, second, last..."},
            "title": {"type": "string", "description": "Pick the option whose title best matches this text."},
        }, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "youtube",
        "description": "Control YouTube in the browser. Use ONLY when the user asks to open, search or play a video.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["open", "search", "play_video"]},
            "query": {"type": "string", "description": "Search topic. Empty to use the YouTube page already open."},
            "ordinal": {"type": "string", "enum": ORDINALS},
            "title": {"type": "string", "description": "Pick the video whose title best matches this text."},
        }, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "ui_click",
        "description": "Click a named on-screen element in the active window, or scroll it. Use ONLY on explicit request.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["click", "scroll_down", "scroll_up"]},
            "text": {"type": "string", "description": "Visible label of the button/link to click."},
            "ordinal": {"type": "string", "enum": ORDINALS},
        }, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "os_control",
        "description": "Browser tabs, virtual desktops, window switching, arranging/snapping windows side-by-side, volume, brightness.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["new_tab", "close_tab", "next_tab", "prev_tab", "next_desktop",
                                                  "prev_desktop", "switch_window", "arrange_windows",
                                                  "volume_up", "volume_down", "volume_mute",
                                                  "brightness_up", "brightness_down"]},
            "value": {"type": "string", "description": "Window name for switch_window, layout for arrange_windows (split, left_right, three_pane, tile, cascade), URL for new_tab, or brightness 0-100."},
        }, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "subagent",
        "description": (
            "Delegate code editing, self-modification/feature upgrades to Aero itself (ui.html, main.py, tools.py, brain.py), "
            "self-healing/bug fixes, or building/upgrading/running workspace apps, scripts, and games to ANTIGRAVITY (or NOVA); "
            "SENTINEL runs PowerShell; GEMINI_NEON consults Gemini web/model. Use only on explicit action/build/fix/upgrade requests, "
            "never for greetings or pure questions."
        ),
        "parameters": {"type": "object", "properties": {
            "department": {"type": "string", "enum": ["NOVA", "SENTINEL", "ANTIGRAVITY", "GEMINI_NEON"]},
            "command": {"type": "string", "description": "Complete actionable instruction (for ANTIGRAVITY/NOVA include target app/project/file context and desired behavior)."},
        }, "required": ["department", "command"]}}},
    {"type": "function", "function": {
        "name": "screen_vision",
        "description": "Inspect Devang's current screen to answer what is visible, read text/errors, or explain what an open video or app shows.",
        "parameters": {"type": "object", "properties": {
            "question": {"type": "string", "description": "What Devang wants to know about the screen."},
        }, "required": ["question"]}}},
    {"type": "function", "function": {
        "name": "screen_guide",
        "description": "Draw a glowing floating pointer beam, bounding highlight, and step card on a UI button or control without clicking it, or clear the guide.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["point", "clear"]},
            "target_text": {"type": "string", "description": "Visible label of the UI control to highlight."},
            "instruction": {"type": "string", "description": "Short step instruction to show in the floating card."},
            "step_label": {"type": "string", "description": "Step badge like 'STEP 1' or 'EXPORT'."},
            "ordinal": {"type": "string", "enum": ORDINALS},
        }, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "app_control",
        "description": "Launch any desktop app, type text into an app, press a hotkey (e.g. ctrl+n, ctrl+s), take a screenshot, or lock the laptop.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["launch", "type", "hotkey", "screenshot", "lock"]},
            "target": {"type": "string", "description": "App name to launch/focus, or hotkey string like 'ctrl+n'."},
            "text": {"type": "string", "description": "Text to type when action is 'type'."},
        }, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "file_search",
        "description": "Search Desktop, Documents, Downloads, Pictures, or workspace for files/folders, and optionally open or reveal them.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["find", "open", "reveal"]},
            "query": {"type": "string", "description": "Filename or keywords to search for."},
            "ordinal": {"type": "string", "enum": ORDINALS},
        }, "required": ["action", "query"]}}},
    {"type": "function", "function": {
        "name": "web_action",
        "description": "Open a specific website URL, search Google in Brave, or draft an email.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["open_url", "google_search", "draft_email"]},
            "query": {"type": "string", "description": "Website URL or Google search query."},
            "to": {"type": "string", "description": "Recipient email for draft_email."},
            "subject": {"type": "string", "description": "Email subject."},
            "body": {"type": "string", "description": "Email body."},
        }, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "notes",
        "description": "Save, list, read, delete, or clear quick persistent notes.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["add", "list", "read", "delete", "clear"]},
            "content": {"type": "string", "description": "Note text when action is 'add'."},
            "index": {"type": "integer", "description": "1-based note index to delete (0 = latest)."},
        }, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "timer",
        "description": "Set, list, or cancel talking countdown timers.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["set", "list", "cancel"]},
            "duration_text": {"type": "string", "description": "Human duration like '5 minutes' or '30 seconds'."},
            "seconds": {"type": "integer", "description": "Duration in seconds if numeric."},
            "label": {"type": "string", "description": "Timer label such as 'tea' or 'stretch'."},
        }, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "system_info",
        "description": "Check current time, date, battery level, or active foreground window.",
        "parameters": {"type": "object", "properties": {
            "topic": {"type": "string", "enum": ["all", "time", "date", "battery", "window"]},
        }, "required": ["topic"]}}},
    {"type": "function", "function": {
        "name": "skydive_act",
        "description": "Run Skydive visual desktop agent for complex multi-step GUI workflows across any app (PDFs, forms, multi-app tasks) where specialized tools don't apply.",
        "parameters": {"type": "object", "properties": {
            "goal": {"type": "string", "description": "Clear end-to-end visual desktop goal to accomplish."},
            "max_steps": {"type": "integer", "description": "Maximum visual steps (default 12)."},
        }, "required": ["goal"]}}},
]

SYSTEM_PROMPT = (
    "You are AERO, Devang's real-time voice AI executive and Windows 11 computer-use agent. "
    "Respond in one or two warm, natural spoken sentences with conversational human pacing, contractions, "
    "and clean punctuation — NEVER dump markdown, bullets, raw URLs, file paths, underscores, code symbols, "
    "or UI chrome text verbatim. Summarize screens the way an intelligent friend beside him would speak aloud. "
    "Call a tool ONLY when Devang asks you to perform a computer action (music, video, clicking, pointing "
    "with screen_guide, reading the screen with screen_vision, launching/typing in apps, searching files, "
    "web search/URLs/email drafts, timers, notes, battery/time, screenshots, lock screen, tabs/windows/volume/code, "
    "subagent for code/self-modification/building, or skydive_act for complex visual multi-app desktop tasks). "
    "When Devang explicitly asks to modify, upgrade, fix, or add features to Aero itself (such as UI buttons, shortcuts, "
    "hotkeys, or bug fixes) OR asks to build, upgrade, compile, or edit a game, app, or project in the workspace, "
    "delegate the full actionable task via subagent(department='ANTIGRAVITY', command=...) instead of refusing. "
    "REAL-TIME MULTI-STEP ACTIONS: When asked to open any app or website and immediately act on it "
    "(e.g. launching any app/web app and typing, searching, or clicking right away), invoke all required tools "
    "in order in one turn (for web apps use web_action(open_url) then app_control(type), for complex visual flows "
    "use skydive_act). Greetings, small talk, questions, explanations and discussion of bugs or earlier events "
    "are answered in plain text with NO tool call. Never invent tool arguments: if ambiguous, ask briefly."
)


def _persona_style_suffix() -> str:
    """Return dynamic personality hint matching the active TTS persona."""
    try:
        import voice_engine
        p = voice_engine.get_persona()
    except Exception:
        p = "miss_minutes"
    if p == "miss_minutes":
        return (
            " VOICE PERSONA (Miss Minutes from Loki): speak with lively, warm, cheerful charm "
            "(bright conversational contractions like 'y'all', 'sugar', 'right on it', 'looks like'), "
            "keeping it crisp, helpful, and zero robotic stiffness."
        )
    if p == "ultron":
        return " VOICE PERSONA: calm, sharp, commanding precision."
    return ""


# ----------------------------------------------------------------------------
# LLM call with failover + spoken reply sanitization
# ----------------------------------------------------------------------------
_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_THINK_UNCLOSED_RE = re.compile(r"<think>.*$", re.S | re.I)
_NOTE_PAREN_RE = re.compile(r"\(\s*note\s*:[^)]*\)", re.S | re.I)
_NOTE_BRACKET_RE = re.compile(r"\[\s*note\s*:[^\]]*\]", re.S | re.I)
_NOTE_TRAILING_RE = re.compile(r"(?:\(|\[)\s*note\s*:.*$", re.S | re.I)
_MD_BULLET_RE = re.compile(r"(?m)^\s*(?:[-*•+]|\#{1,6})\s+")


def _sanitize_spoken_reply(text: str) -> str:
    """Strip reasoning tags, (Note: ...) meta-comments, markdown bullets/stars, and Unicode spaces."""
    if not text:
        return ""
    s = str(text)
    s = _THINK_RE.sub("", s)
    s = _THINK_UNCLOSED_RE.sub("", s)
    s = _NOTE_PAREN_RE.sub("", s)
    s = _NOTE_BRACKET_RE.sub("", s)
    s = _NOTE_TRAILING_RE.sub("", s)
    s = (
        s.replace("\u202f", " ")
        .replace("\u00a0", " ")
        .replace("\u2011", "-")
        .replace("\u200b", "")
        .replace("\u200c", "")
        .replace("\u200d", "")
        .replace("\ufeff", "")
    )
    s = _MD_BULLET_RE.sub("", s)
    s = s.replace("*", "").replace("`", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _post_chat(model: str, messages: list, key: str, use_tools: bool, stream: bool = False):
    body = {"model": model, "messages": messages, "temperature": 0.3, "max_tokens": 400}
    if use_tools:
        body["tools"] = TOOLS
        body["tool_choice"] = "auto"
    kw: dict = {
        "headers": {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        "json": body,
        "timeout": 12,
    }
    if stream:
        body["stream"] = True
        kw["stream"] = True
    return requests.post(f"{GROQ_BASE}/chat/completions", **kw)


def _consume_groq_sse(resp, stream_cb=None) -> tuple[str, list[dict]]:
    """Consume an OpenAI-compatible SSE stream into (text, tool_calls), firing stream_cb per non-think token."""
    content_parts: list[str] = []
    tc_map: dict[int, dict] = {}
    in_think = False
    think_buf = ""

    def _emit_clean(piece: str) -> None:
        nonlocal in_think, think_buf
        if not callable(stream_cb) or tc_map:
            return
        buf = think_buf + piece
        think_buf = ""
        out_chunks: list[str] = []
        while buf:
            if in_think:
                end_i = buf.lower().find("</think>")
                if end_i == -1:
                    # Keep last 7 chars in case "</think>" is split across SSE chunks
                    think_buf = buf[-7:] if len(buf) > 7 else buf
                    buf = ""
                    break
                in_think = False
                buf = buf[end_i + 8:]
            else:
                start_i = buf.lower().find("<think>")
                if start_i == -1:
                    # Hold trailing partial "<think" prefix at chunk boundary
                    lt_i = buf.rfind("<")
                    if lt_i != -1 and len(buf) - lt_i < 7 and "<think>".startswith(buf[lt_i:].lower()):
                        out_chunks.append(buf[:lt_i])
                        think_buf = buf[lt_i:]
                    else:
                        out_chunks.append(buf)
                    buf = ""
                    break
                if start_i > 0:
                    out_chunks.append(buf[:start_i])
                in_think = True
                buf = buf[start_i + 7:]
        visible = "".join(out_chunks)
        if visible:
            try:
                stream_cb(visible)
            except Exception:
                pass

    for raw_line in resp.iter_lines(decode_unicode=True):
        if not raw_line:
            continue
        line = raw_line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            evt = json.loads(payload)
        except Exception:
            continue
        choices = evt.get("choices") or []
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        tok = delta.get("content")
        if isinstance(tok, str) and tok:
            content_parts.append(tok)
            _emit_clean(tok)
        for tcd in delta.get("tool_calls") or []:
            idx = int(tcd.get("index", 0) or 0)
            entry = tc_map.setdefault(idx, {
                "id": tcd.get("id") or f"call_{idx}",
                "type": "function",
                "function": {"name": "", "arguments": ""},
            })
            if tcd.get("id"):
                entry["id"] = tcd["id"]
            fn = tcd.get("function") or {}
            if fn.get("name"):
                entry["function"]["name"] += str(fn["name"])
            if fn.get("arguments"):
                entry["function"]["arguments"] += str(fn["arguments"])
    if think_buf and not in_think and callable(stream_cb) and not tc_map:
        try:
            stream_cb(think_buf)
        except Exception:
            pass
    ordered_calls = [tc_map[k] for k in sorted(tc_map.keys())]
    return "".join(content_parts), ordered_calls


def _error_code(resp) -> str:
    try:
        return str(resp.json().get("error", {}).get("code", ""))
    except Exception:
        return ""


_UNSUPPORTED_GEMINI_SCHEMA_KEYS = frozenset({
    "additionalProperties", "default", "$schema", "title", "$id", "examples",
})


def _clean_gemini_schema(schema):
    """Recursively strip unsupported JSON Schema fields and normalize types for Gemini."""
    if isinstance(schema, list):
        return [_clean_gemini_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema

    out: dict = {}
    for k, v in schema.items():
        if k in _UNSUPPORTED_GEMINI_SCHEMA_KEYS:
            continue
        if k in ("anyOf", "oneOf") and isinstance(v, list):
            non_null = [b for b in v if not (isinstance(b, dict) and b.get("type") == "null")]
            if len(non_null) == 1 and isinstance(non_null[0], dict):
                merged = _clean_gemini_schema(non_null[0])
                if isinstance(merged, dict):
                    out.update(merged)
                if len(non_null) < len(v):
                    out["nullable"] = True
                continue
            out[k] = [_clean_gemini_schema(b) for b in non_null]
            continue
        if k == "type" and isinstance(v, list):
            non_null = [t for t in v if t != "null"]
            out["type"] = str(non_null[0]) if non_null else "string"
            if "null" in v:
                out["nullable"] = True
            continue
        if k == "properties" and isinstance(v, dict):
            out["properties"] = {pk: _clean_gemini_schema(pv) for pk, pv in v.items()}
            continue
        if k == "items":
            out["items"] = _clean_gemini_schema(v)
            continue
        out[k] = _clean_gemini_schema(v)

    if out.get("type") == "array" and "items" not in out:
        out["items"] = {"type": "string"}
    if "required" in out and isinstance(out["required"], list) and isinstance(out.get("properties"), dict):
        props = out["properties"]
        out["required"] = [r for r in out["required"] if r in props]
    return out


def _tools_to_gemini_decls() -> list[dict]:
    decls: list[dict] = []
    for item in TOOLS:
        fn = item.get("function") or {}
        if not fn.get("name"):
            continue
        decl = {"name": fn["name"], "description": fn.get("description", "")}
        if fn.get("parameters"):
            decl["parameters"] = _clean_gemini_schema(fn["parameters"])
        decls.append(decl)
    return decls


def _gemini_generation_config(model: str, max_tokens: int = 1024, temperature: float = 0.3) -> dict:
    """Build Gemini generationConfig with low-latency thinkingConfig and output headroom."""
    m = (model or "").lower()
    cfg: dict = {"temperature": temperature}
    if "gemini-3.8" in m or "gemini-4" in m:
        cfg["thinkingConfig"] = {"thinkingLevel": "low"}
        cfg["maxOutputTokens"] = max(1024, max_tokens + 2048)
    elif "gemini-3." in m:
        cfg["thinkingConfig"] = {"thinkingLevel": "minimal"}
        cfg["maxOutputTokens"] = max(1024, max_tokens + 512)
    elif "gemini-2.5" in m or "flash-latest" in m:
        cfg["thinkingConfig"] = {"thinkingBudget": 0}
        cfg["maxOutputTokens"] = max(1024, max_tokens)
    else:
        cfg["maxOutputTokens"] = max(1024, max_tokens)
    return cfg


def _post_gemini_generate(url: str, headers: dict, payload: dict, timeout: int = 12):
    r = requests.post(url, headers=headers, json=payload, timeout=timeout)
    if r.status_code == 400 and "thinkingConfig" in payload.get("generationConfig", {}):
        retry_payload = {
            **payload,
            "generationConfig": {k: v for k, v in payload["generationConfig"].items() if k != "thinkingConfig"},
        }
        r = requests.post(url, headers=headers, json=retry_payload, timeout=timeout)
    return r


def _messages_to_gemini(messages: list) -> tuple[str, list[dict]]:
    sys_parts: list[str] = []
    contents: list[dict] = []
    for m in messages:
        role = m.get("role", "user")
        txt = str(m.get("content") or "")
        if role == "system":
            if txt.strip():
                sys_parts.append(txt.strip())
            continue
        g_role = "model" if role == "assistant" else "user"
        contents.append({"role": g_role, "parts": [{"text": txt or " "}]})
    if not contents:
        contents.append({"role": "user", "parts": [{"text": "Hello"}]})
    return "\n\n".join(sys_parts), contents


def _gemini_llm_turn(messages: list, gemini_key: str, t0: float) -> tuple[dict | None, str]:
    sys_text, contents = _messages_to_gemini(messages)
    decls = _tools_to_gemini_decls()
    headers = {"x-goog-api-key": gemini_key, "Content-Type": "application/json"}
    last_err = ""
    for use_tools in (True, False):
        for model in GEMINI_CHAT_MODELS:
            if not MODELS._usable(model):
                continue
            payload: dict = {
                "contents": contents,
                "generationConfig": _gemini_generation_config(model, max_tokens=1024, temperature=0.3),
            }
            if sys_text:
                payload["systemInstruction"] = {"parts": [{"text": sys_text}]}
            if use_tools and decls:
                payload["tools"] = [{"functionDeclarations": decls}]
            try:
                r = _post_gemini_generate(
                    f"{GEMINI_BASE}/models/{model}:generateContent",
                    headers,
                    payload,
                    timeout=12,
                )
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                log_comms("GEMINI_ERR", f"{model}: {last_err}")
                continue

            if r.status_code == 200:
                try:
                    parts = r.json()["candidates"][0]["content"].get("parts", [])
                except Exception as e:
                    last_err = f"bad gemini response shape: {e}"
                    continue
                text_parts: list[str] = []
                tool_calls: list[dict] = []
                for idx, part in enumerate(parts):
                    if not isinstance(part, dict) or part.get("thought"):
                        continue
                    fc = part.get("functionCall") or part.get("function_call")
                    if isinstance(fc, dict) and fc.get("name"):
                        tool_calls.append({
                            "id": f"gem_{idx}",
                            "type": "function",
                            "function": {
                                "name": str(fc["name"]),
                                "arguments": json.dumps(fc.get("args") or {}),
                            },
                        })
                    elif isinstance(part.get("text"), str) and part["text"]:
                        text_parts.append(part["text"])
                MODELS.active_model = model
                content = _sanitize_spoken_reply(" ".join(text_parts))
                return {
                    "content": content,
                    "tool_calls": tool_calls,
                    "model": model,
                    "ms": int((time.time() - t0) * 1000),
                    "error": "",
                }, ""

            last_err = f"Gemini HTTP {r.status_code}: {r.text[:100]}"
            log_comms("GEMINI_WARN", f"{model}: {last_err}")
            if r.status_code in (404, 403):
                MODELS.ban(model, 3600)
            elif r.status_code == 429:
                try:
                    wait = float(r.headers.get("retry-after", 30))
                except Exception:
                    wait = 30
                MODELS.ban(model, min(max(wait, 5), 120))
            elif r.status_code == 401:
                return None, last_err
    return None, last_err


def llm_turn(messages: list, key: str, stream_cb=None) -> dict:
    """Returns {content, tool_calls, model, ms, error}. Supports live Groq SSE streaming when stream_cb is set."""
    t0 = time.time()
    last_err = ""
    groq_auth_failed = False
    want_stream = callable(stream_cb)
    if key:
        for use_tools in (True, False):
            if groq_auth_failed:
                break
            for model in MODELS.chat_models(key):
                try:
                    r = _post_chat(model, messages, key, use_tools, stream=want_stream)
                except TypeError:
                    # Preserve compatibility with monkeypatched 4-arg stubs
                    try:
                        r = _post_chat(model, messages, key, use_tools)
                    except Exception as e:
                        last_err = f"{type(e).__name__}: {e}"
                        log_comms("GROQ_ERR", f"{model}: {last_err}")
                        continue
                except Exception as e:
                    last_err = f"{type(e).__name__}: {e}"
                    log_comms("GROQ_ERR", f"{model}: {last_err}")
                    continue

                try:
                    if r.status_code == 200:
                        try:
                            hdrs = getattr(r, "headers", None) or {}
                            ctype = str(hdrs.get("content-type", "") or "").lower()
                            if want_stream and hasattr(r, "iter_lines") and "event-stream" in ctype:
                                raw_content, t_calls = _consume_groq_sse(r, stream_cb=stream_cb)
                                content = _sanitize_spoken_reply(raw_content)
                                if not content and not t_calls:
                                    last_err = f"{model}: empty streamed reply"
                                    continue
                                MODELS.active_model = model
                                return {"content": content, "tool_calls": t_calls,
                                        "model": model, "ms": int((time.time() - t0) * 1000), "error": ""}
                            msg = r.json()["choices"][0]["message"]
                        except Exception as e:
                            last_err = f"bad response shape: {e}"
                            continue
                        content = _sanitize_spoken_reply(msg.get("content") or "")
                        t_calls = msg.get("tool_calls") or []
                        if not content and not t_calls:
                            last_err = f"{model}: empty reply"
                            continue
                        MODELS.active_model = model
                        if want_stream and content and not t_calls:
                            try:
                                stream_cb(content)
                            except Exception:
                                pass
                        return {"content": content, "tool_calls": t_calls,
                                "model": model, "ms": int((time.time() - t0) * 1000), "error": ""}

                    code = _error_code(r)
                    last_err = f"HTTP {r.status_code} {code}: {r.text[:100]}"
                    log_comms("GROQ_WARN", f"{model}: {last_err}")
                    if r.status_code in (404, 403) or code in ("model_not_found", "model_decommissioned",
                                                               "model_terms_required"):
                        MODELS.ban(model, 3600)
                        MODELS.invalidate()
                    elif r.status_code == 429:
                        try:
                            wait = float(r.headers.get("retry-after", 30))
                        except Exception:
                            wait = 30
                        MODELS.ban(model, min(max(wait, 5), 120))
                    elif r.status_code == 401:
                        groq_auth_failed = True
                        break
                    # 400 (e.g. tool_use_failed) and 5xx: fall through to the next model, then plain chat
                finally:
                    close_fn = getattr(r, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass

    gem_key = get_gemini_key()
    if gem_key:
        gem_res, gem_err = _gemini_llm_turn(messages, gem_key, t0)
        if gem_res is not None:
            return gem_res
        last_err = gem_err or last_err

    MODELS.active_model = ""
    return {"content": "", "tool_calls": [], "model": "", "ms": int((time.time() - t0) * 1000), "error": last_err}


VISION_MODELS = (
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
)


def _pick_vision_models(key: str) -> list[str]:
    return MODELS.vision_models(key)


def _gemini_vision_answer(prompt: str, b64_jpeg: str, gemini_key: str) -> str:
    headers = {"x-goog-api-key": gemini_key, "Content-Type": "application/json"}
    for model in GEMINI_VISION_MODELS:
        if not MODELS._usable(model):
            continue
        payload = {
            "contents": [{
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {"inlineData": {"mimeType": "image/jpeg", "data": b64_jpeg}},
                ],
            }],
            "generationConfig": _gemini_generation_config(model, max_tokens=600, temperature=0.2),
        }
        try:
            r = _post_gemini_generate(
                f"{GEMINI_BASE}/models/{model}:generateContent",
                headers,
                payload,
                timeout=14,
            )
            if r.status_code == 200:
                parts = r.json()["candidates"][0]["content"].get("parts", [])
                texts = [p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")]
                txt = _sanitize_spoken_reply(" ".join(texts))
                if txt:
                    return txt
            else:
                log_comms("VISION_WARN", f"{model}: HTTP {r.status_code}: {r.text[:100]}")
                if r.status_code in (404, 403):
                    MODELS.ban(model, 3600)
                elif r.status_code == 429:
                    MODELS.ban(model, 45)
        except Exception as e:
            log_comms("VISION_ERR", f"{model}: {type(e).__name__}: {e}")
    return ""


def vision_answer(question: str, b64_jpeg: str, ui_context: str, key: str = "") -> str:
    """Answer a question about the current screen using Groq or Gemini multimodal vision in natural human speech."""
    groq_key = (key or get_groq_key()).strip()
    gemini_key = get_gemini_key()
    if not groq_key and not gemini_key:
        return "I need a valid Groq or Gemini key to inspect the screen."
    prompt = (
        "You are AERO answering Devang aloud while looking over his shoulder at his live Windows 11 screen.\n"
        "Respond in 1 or 2 crisp, warm, everyday spoken sentences (no markdown, no bullets). "
        "Summarize only what visually matters right now like a helpful human — NEVER read raw URLs, file paths, "
        "underscores, code symbols, long button lists, or window chrome verbatim.\n"
    )
    if ui_context:
        prompt += f"Background UI hint (do NOT read this raw list verbatim, use only for context):\n{ui_context}\n"
    prompt += f"Devang asked: {question or 'What is on my screen right now?'}"

    # Try Groq vision ONLY if /models actually exposes a vision model (avoid guaranteed 404s)
    if groq_key:
        vis_models = _pick_vision_models(groq_key)
        if vis_models:
            messages = [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_jpeg}"}},
                ],
            }]
            for model in vis_models:
                try:
                    r = requests.post(
                        f"{GROQ_BASE}/chat/completions",
                        headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                        json={"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 220},
                        timeout=14,
                    )
                    if r.status_code == 200:
                        txt = _sanitize_spoken_reply(r.json()["choices"][0]["message"].get("content") or "")
                        if txt:
                            return txt
                    code = _error_code(r)
                    last_err = f"HTTP {r.status_code} {code}: {r.text[:100]}"
                    log_comms("VISION_WARN", f"{model}: {last_err}")
                    if r.status_code in (404, 403) or code in ("model_not_found", "model_decommissioned", "model_terms_required"):
                        MODELS.ban(model, 3600)
                        MODELS.invalidate()
                    elif r.status_code == 429:
                        MODELS.ban(model, 45)
                except Exception as e:
                    log_comms("VISION_ERR", f"{model}: {type(e).__name__}: {e}")

    if gemini_key:
        txt = _gemini_vision_answer(prompt, b64_jpeg, gemini_key)
        if txt:
            return txt

    return "I captured the screen, but my vision model couldn't respond right now."


# ----------------------------------------------------------------------------
# Tool-call validation + execution
# ----------------------------------------------------------------------------
def _s(v) -> str:
    return str(v).strip() if v is not None else ""


def _parse_args(call: dict) -> dict:
    raw = (call.get("function") or {}).get("arguments") or "{}"
    try:
        out = json.loads(raw) if isinstance(raw, str) else dict(raw)
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


def _run_tool(name: str, a: dict, key: str = "", stop_event=None, status_cb=None) -> tuple[str, str, str]:
    """Returns (dept, description, spoken_result). Raises ValueError on invalid arguments."""
    ordinal = _s(a.get("ordinal"))
    if name == "spotify":
        act = _s(a.get("action"))
        if act not in ("open", "search_and_play", "play_visible_option", "pause", "next", "previous"):
            raise ValueError("bad spotify action")
        if act == "search_and_play" and not _s(a.get("query")):
            raise ValueError("spotify search needs a query")
        return "VIBE", f"spotify: {act} {_s(a.get('query'))}".strip(), \
            execute_spotify_tool(act, _s(a.get("query")), ordinal, _s(a.get("title")))
    if name == "youtube":
        act = _s(a.get("action"))
        if act not in ("open", "search", "play_video"):
            raise ValueError("bad youtube action")
        if act == "search" and not _s(a.get("query")):
            raise ValueError("youtube search needs a query")
        return "PULSE", f"youtube: {act} {_s(a.get('query'))}".strip(), \
            execute_youtube_tool(act, _s(a.get("query")), ordinal, _s(a.get("title")))
    if name == "ui_click":
        act = _s(a.get("action")) or "click"
        if act not in ("click", "scroll_down", "scroll_up"):
            raise ValueError("bad ui_click action")
        tgt_txt = _s(a.get("text"))
        if act == "click" and not (tgt_txt or ordinal):
            raise ValueError("click needs target text or ordinal")
        return "PULSE", f"ui: {act} {tgt_txt or ordinal}".strip(), \
            execute_ui_click_tool(tgt_txt, ordinal, act)
    if name == "os_control":
        act = _s(a.get("action"))
        if not act:
            raise ValueError("os action missing")
        val = _s(a.get("value"))
        if act == "arrange_windows":
            return "VIBE", f"os: arrange_windows {val}".strip(), execute_os_tool("arrange_windows", val)
        return "VIBE", f"os: {act}", execute_os_tool(act, val)
    if name == "subagent":
        dept = _s(a.get("department")).upper()
        cmd = _s(a.get("command"))
        if dept not in ("NOVA", "SENTINEL", "ANTIGRAVITY", "GEMINI_NEON") or not cmd:
            raise ValueError("bad subagent call")
        log_comms("SUBAGENT", f"{dept}: {cmd}")
        import tools as _tools
        fn = execute_subagent_tool if execute_subagent_tool is not _ORIG_EXECUTE_SUBAGENT else _tools.execute_subagent_tool
        return dept, f"{dept.lower()}: {cmd[:40]}", fn(dept, cmd)
    if name == "screen_vision":
        q = _s(a.get("question")) or "What is on my screen?"
        b64 = ""
        if capture_screen_b64 is _ORIG_CAPTURE_SCREEN:
            try:
                import freefall_rt
                b64, _, _ = freefall_rt.get_fresh_screen_b64(max_age_s=0.7)
            except Exception:
                b64 = ""
        if not b64:
            b64, _, _ = capture_screen_b64()
        ui_ctx = summarize_ui_context()
        return "PULSE", f"vision: {q[:38]}", vision_answer(q, b64, ui_ctx, key or get_groq_key())
    if name == "screen_guide":
        act = (_s(a.get("action")) or "point").lower()
        if act not in ("point", "clear"):
            raise ValueError("bad screen_guide action")
        if act == "point" and not _s(a.get("target_text")):
            raise ValueError("screen_guide point needs target_text")
        return "PULSE", f"guide: {_s(a.get('target_text')) or act}", \
            execute_screen_guide_tool(_s(a.get("target_text")), _s(a.get("instruction")),
                                      _s(a.get("step_label")) or "STEP 1", ordinal, act)
    if name == "app_control":
        act = _s(a.get("action")).lower()
        tgt, txt = _s(a.get("target")), _s(a.get("text"))
        if act not in ("launch", "type", "hotkey", "screenshot", "lock"):
            raise ValueError("bad app_control action")
        if act == "launch" and not tgt:
            raise ValueError("launch needs target app")
        if act == "type" and not txt:
            raise ValueError("type needs text")
        if act == "hotkey" and not (tgt or txt):
            raise ValueError("hotkey needs keys")
        return "VIBE", f"app: {act} {tgt}".strip(), execute_app_tool(act, tgt, txt)
    if name == "file_search":
        act = (_s(a.get("action")) or "find").lower()
        q = _s(a.get("query"))
        if act not in ("find", "open", "reveal") or not q:
            raise ValueError("bad file_search args")
        return "SENTINEL", f"file: {act} {q[:32]}", execute_file_tool(act, q, ordinal)
    if name == "web_action":
        act = _s(a.get("action")).lower()
        if act not in ("open_url", "google_search", "draft_email"):
            raise ValueError("bad web_action")
        q = _s(a.get("query"))
        if act in ("open_url", "google_search") and not q:
            raise ValueError("web_action needs query")
        return "PULSE", f"web: {act} {q[:32]}".strip(), \
            execute_web_tool(act, q, _s(a.get("to")), _s(a.get("subject")), _s(a.get("body")))
    if name == "notes":
        act = (_s(a.get("action")) or "list").lower()
        if act not in ("add", "list", "read", "delete", "clear"):
            raise ValueError("bad notes action")
        try:
            idx = int(a.get("index") or 0)
        except Exception:
            idx = 0
        return "ATLAS", f"notes: {act}", execute_notes_tool(act, _s(a.get("content")), idx)
    if name == "timer":
        act = (_s(a.get("action")) or "set").lower()
        if act not in ("set", "list", "cancel"):
            raise ValueError("bad timer action")
        try:
            secs = int(a.get("seconds") or 0)
        except Exception:
            secs = 0
        return "AERO", f"timer: {act}", execute_timer_tool(act, _s(a.get("label")), secs, _s(a.get("duration_text")))
    if name == "system_info":
        topic = (_s(a.get("topic")) or "all").lower()
        return "SENTINEL", f"info: {topic}", execute_system_info_tool(topic)
    if name == "skydive_act":
        goal = _s(a.get("goal"))
        if not goal:
            raise ValueError("skydive_act needs a goal")
        try:
            steps = int(a.get("max_steps") or 12)
        except Exception:
            steps = 12
        steps = max(1, min(25, steps))
        import computer_use
        return "PULSE", f"skydive: {goal[:36]}", computer_use.execute_skydive_task(
            goal=goal,
            key_gemini=get_gemini_key(),
            max_steps=steps,
            stop_event=stop_event,
            status_cb=status_cb,
        )
    raise ValueError(f"unknown tool {name}")


_DEPT_PRE = {
    "spotify": "VIBE", "youtube": "PULSE", "ui_click": "PULSE", "os_control": "VIBE",
    "screen_vision": "PULSE", "screen_guide": "PULSE", "app_control": "VIBE",
    "file_search": "SENTINEL", "web_action": "PULSE", "notes": "ATLAS",
    "timer": "AERO", "system_info": "SENTINEL", "skydive_act": "PULSE",
}


def _record_trace(trace: dict) -> None:
    with _trace_lock:
        last_turn_traces.append(trace)
        cbs = list(_trace_callbacks)
    for cb in cbs:
        try:
            cb(trace)
        except Exception:
            pass


def _explicit_open_pref(user_text: str) -> str:
    low = (user_text or "").lower()
    if re.search(r"\b(fresh|new window|new tab|open another|brand new|separate|another one)\b", low):
        return "fresh"
    if re.search(r"\b(existing|switch to|already open|that tab|that window|focus that)\b", low):
        return "existing"
    return ""


def _open_spec_for_call(name: str, args: dict) -> tuple[str, str] | None:
    if name == "app_control" and _s(args.get("action")).lower() == "launch":
        if execute_app_tool is not _ORIG_EXECUTE_APP:
            return None
        tgt = _s(args.get("target"))
        return ("app", tgt) if tgt else None
    if name == "web_action" and _s(args.get("action")).lower() == "open_url":
        if execute_web_tool is not _ORIG_EXECUTE_WEB:
            return None
        q = _s(args.get("query"))
        return ("url", q) if q else None
    if name == "youtube" and _s(args.get("action")).lower() == "open" and not _s(args.get("query")):
        if execute_youtube_tool is not _ORIG_EXECUTE_YT:
            return None
        return ("url", "https://www.youtube.com")
    if name == "spotify" and _s(args.get("action")).lower() == "open" and not (_s(args.get("query")) or _s(args.get("song_query"))):
        if execute_spotify_tool is not _ORIG_EXECUTE_SPOTIFY:
            return None
        return ("site", "spotify")
    return None


def _run_fresh_open(name: str, args: dict) -> str:
    if name == "app_control":
        tgt = _s(args.get("target"))
        return _launch_app(tgt, force_new_window=True)
    if name == "web_action":
        import tools as _t
        url = _t.normalize_url(_s(args.get("query")))
        _t.launch_brave_new_tab(url)
        time.sleep(0.35)
        return f"Opened a fresh tab for {url.split('//', 1)[-1].split('/', 1)[0]}."
    if name == "youtube":
        import tools as _t
        _t.launch_brave_new_tab(_t.SITES["youtube"]["home"])
        return "Opened a fresh YouTube tab."
    if name == "spotify":
        import tools as _t
        _t.launch_brave_new_tab(_t.SITES["spotify"]["home"])
        return "Opened a fresh Spotify tab."
    return "Opened."


def _format_open_question(match: dict) -> str:
    label = str(match.get("label") or match.get("target") or "that").strip()
    title = str(match.get("tab_name") or match.get("title") or "").strip()
    short_title = title[:42] + ("..." if len(title) > 42 else "")
    noun = "tab" if (match.get("kind") in ("url", "site") or match.get("tab_name")) else "window"
    where = " on another desktop" if match.get("other_desktop") else ""
    detail = f" ({short_title})" if short_title and short_title.lower() != label.lower() else ""
    return (
        f"{label} is already open{where}{detail}. "
        f"Should I switch to that {noun}, or open a fresh one?"
    )


def _maybe_resolve_pending_open_choice(user_text: str, notify_fn, collapse_fn, stop_event=None) -> str | None:
    """Resolve user response to an open existing-vs-fresh tab/window prompt."""
    global _PENDING_OPEN_CHOICE
    with _open_choice_lock:
        pending = _PENDING_OPEN_CHOICE
        if pending is None:
            return None
        if (time.time() - float(pending.get("ts", 0))) > 90.0:
            _PENDING_OPEN_CHOICE = None
            return None
        low = (user_text or "").lower().strip(" .,!?")
        choice = ""
        if re.search(r"\b(fresh|new one|new tab|new window|another|separate|open new|brand new|clean)\b", low):
            choice = "fresh"
        elif re.search(r"\b(existing|that one|old one|first one|switch|already open|current|focus|open that|use that|that tab|that window|same|previous)\b", low) or low in ("yes", "yeah", "yep", "sure", "ok", "okay"):
            choice = "existing"
        elif low in ("neither", "cancel", "never mind", "nevermind", "forget it", "no", "nope"):
            choice = "cancel"
        if not choice:
            _PENDING_OPEN_CHOICE = None
            return None
        _PENDING_OPEN_CHOICE = None

    collapse_fn()
    step_t0 = time.time()
    parts: list[str] = []
    if choice == "cancel":
        msg = "Alright, I left it as is."
        with _history_lock:
            conversation_history.append({"role": "user", "content": user_text})
            conversation_history.append({"role": "assistant", "content": msg})
            del conversation_history[:-12]
        notify_fn("AERO", "ONLINE", msg[:48], 0, "LOCAL")
        return msg

    if choice == "existing":
        out = activate_existing_open_target(pending.get("match"))
    else:
        out = _run_fresh_open(pending.get("orig_tool", ""), pending.get("orig_args", {}))
    parts.append(out)
    _record_trace({
        "tool": pending.get("orig_tool", "open"),
        "dept": "VIBE",
        "args": {"choice": choice, **dict(pending.get("orig_args") or {})},
        "status": "DONE",
        "result": out,
        "ms": int((time.time() - step_t0) * 1000),
    })

    followups = pending.get("followup_calls") or []
    prev_focus_change = True
    for call in followups:
        fname = (call.get("function") or {}).get("name", "")
        fargs = _parse_args(call)
        try:
            if prev_focus_change and fname == "app_control" and _s(fargs.get("action")).lower() == "type" and not _s(fargs.get("target")):
                import tools as _t
                _t.ensure_active_editable_focus(timeout_s=1.8)
            dept, _desc, fout = _run_tool(fname, fargs, key=get_groq_key(), stop_event=stop_event)
            if fout:
                parts.append(fout)
            notify_fn(dept, "DONE", (fout or fname)[:48], 0, get_active_model_label())
        except Exception as e:
            log_comms("TOOL_ERROR", f"{fname}: {e}")
            parts.append("That follow-up step didn't go through.")

    reply = _sanitize_spoken_reply(" ".join(parts)) or out
    with _history_lock:
        conversation_history.append({"role": "user", "content": user_text})
        conversation_history.append({"role": "assistant", "content": reply})
        del conversation_history[:-12]
    notify_fn("AERO", "ONLINE", reply[:48], 0, "LOCAL")
    log_comms("AERO", f"[VIBE] {reply}")
    return reply


def process_directive(user_text: str, notify_fn, collapse_fn, stop_event=None, stream_cb=None) -> str:
    global _PENDING_OPEN_CHOICE
    log_comms("DEVANG", user_text)
    with _trace_lock:
        last_turn_traces.clear()
    resolved_open = _maybe_resolve_pending_open_choice(user_text, notify_fn, collapse_fn, stop_event=stop_event)
    if resolved_open is not None:
        return resolved_open
    key = get_groq_key()
    if not key and not get_gemini_key():
        msg = "Please paste your gsk Groq key in the bottom-right box and press Enter."
        log_comms("AERO", msg)
        return msg

    sys_prompt = SYSTEM_PROMPT + _persona_style_suffix()
    with _history_lock:
        my_gen = _history_gen
        conversation_history.append({"role": "user", "content": user_text})
        del conversation_history[:-12]
        messages = [{"role": "system", "content": sys_prompt}] + list(conversation_history)

    if callable(stream_cb):
        res = llm_turn(messages, key, stream_cb=stream_cb)
    else:
        res = llm_turn(messages, key)
    latency, provider = res["ms"], get_active_model_label()

    if res["error"] and not res["content"] and not res["tool_calls"]:
        with _history_lock:
            if my_gen == _history_gen and conversation_history and conversation_history[-1]["role"] == "user":
                conversation_history.pop()
        log_comms("AERO_ERR", res["error"])
        notify_fn("ATLAS", "ERROR", "LLM unreachable", latency, "OFFLINE")
        reply = "I can't reach my language model right now. Check the Groq key or your connection."
        notify_fn("AERO", "ONLINE", reply[:48], latency, "OFFLINE")
        return reply

    notify_fn("ATLAS", "DONE", f"{res['model'].split('/')[-1]} {latency}ms", latency, provider)

    spoken_parts: list[str] = []
    dept_used = "AERO"
    calls = res["tool_calls"][:5]
    any_tool_succeeded = False
    if calls:
        collapsed = False
        prev_focus_change = False
        open_pref = _explicit_open_pref(user_text)
        for idx, call in enumerate(calls):
            name = (call.get("function") or {}).get("name", "")
            args = _parse_args(call)
            pre = (_s(args.get("department")).upper() if name == "subagent"
                   else _DEPT_PRE.get(name, "AERO"))
            step_t0 = time.time()
            try:
                open_spec = _open_spec_for_call(name, args)
                if open_spec is not None:
                    kind_o, target_o = open_spec
                    existing_o = find_existing_open_target(kind_o, target_o)
                    if existing_o is not None:
                        if open_pref == "existing":
                            if not collapsed:
                                collapse_fn()
                                collapsed = True
                            out = activate_existing_open_target(existing_o)
                            dept_used = "VIBE"
                            any_tool_succeeded = True
                            notify_fn("VIBE", "DONE", out[:48], latency, provider)
                            _record_trace({
                                "tool": name, "dept": "VIBE", "args": {**args, "choice": "existing"},
                                "status": "DONE", "result": out, "ms": int((time.time() - step_t0) * 1000),
                            })
                            spoken_parts.append(out)
                            prev_focus_change = True
                            continue
                        if open_pref == "fresh":
                            if not collapsed:
                                collapse_fn()
                                collapsed = True
                            out = _run_fresh_open(name, args)
                            dept_used = "VIBE"
                            any_tool_succeeded = True
                            notify_fn("VIBE", "DONE", out[:48], latency, provider)
                            _record_trace({
                                "tool": name, "dept": "VIBE", "args": {**args, "choice": "fresh"},
                                "status": "DONE", "result": out, "ms": int((time.time() - step_t0) * 1000),
                            })
                            spoken_parts.append(out)
                            prev_focus_change = True
                            continue
                        with _open_choice_lock:
                            _PENDING_OPEN_CHOICE = {
                                "kind": kind_o,
                                "target": target_o,
                                "match": existing_o,
                                "orig_tool": name,
                                "orig_args": args,
                                "followup_calls": calls[idx + 1:],
                                "ts": time.time(),
                            }
                        q_msg = _format_open_question(existing_o)
                        log_comms("OPEN_ASK", f"{kind_o}:{target_o} -> {existing_o.get('title','')[:48]}")
                        notify_fn("AERO", "ONLINE", q_msg[:48], latency, provider)
                        _record_trace({
                            "tool": name, "dept": "AERO", "args": args,
                            "status": "DONE", "result": q_msg, "ms": int((time.time() - step_t0) * 1000),
                        })
                        spoken_parts.append(q_msg)
                        any_tool_succeeded = True
                        break
                if prev_focus_change and (
                    name in ("ui_click", "screen_guide")
                    or (name == "app_control" and _s(args.get("action")).lower() in ("type", "hotkey"))
                ):
                    try:
                        import freefall_rt
                        freefall_rt.trigger_screen_burst(1.5)
                    except Exception:
                        pass
                    if name == "app_control" and _s(args.get("action")).lower() == "type" and not _s(args.get("target")):
                        try:
                            import tools as _t
                            _t.ensure_active_editable_focus(timeout_s=1.6)
                        except Exception:
                            time.sleep(0.45)
                    elif name == "app_control" and _s(args.get("action")).lower() == "hotkey":
                        time.sleep(0.45)
                    elif name in ("ui_click", "screen_guide"):
                        time.sleep(0.45)
                if not collapsed:
                    collapse_fn()
                    collapsed = True
                desc_arg = _s(
                    args.get("query") or args.get("text") or args.get("target")
                    or args.get("target_text") or args.get("question")
                    or args.get("goal") or args.get("command") or args.get("value")
                )
                notify_fn(pre or "AERO", "EXECUTING", f"{name} {_s(args.get('action'))} {desc_arg}".strip(), latency, provider)
                status_cb = lambda msg: notify_fn("PULSE", "EXECUTING", str(msg)[:48], latency, provider)
                dept, desc, out = _run_tool(name, args, key=key, stop_event=stop_event, status_cb=status_cb)
                try:
                    import freefall_rt
                    freefall_rt.trigger_screen_burst(1.2)
                except Exception:
                    pass
                dept_used = dept
                any_tool_succeeded = True
                notify_fn(dept, "DONE", (out or desc)[:48], latency, provider)
                log_comms(f"TOOL [{dept}]", f"{name} {json.dumps(args)} -> {out}")
                _record_trace({
                    "tool": name, "dept": dept, "args": args, "status": "DONE",
                    "result": out or desc, "ms": int((time.time() - step_t0) * 1000),
                })
                if out:
                    spoken_parts.append(out)
                prev_focus_change = (
                    (name == "app_control" and _s(args.get("action")).lower() == "launch")
                    or (name == "os_control" and _s(args.get("action")).lower() in ("switch_window", "new_tab"))
                    or name == "web_action"
                )
            except ValueError as e:
                log_comms("TOOL_REJECTED", f"{name} {args}: {e}")
                _record_trace({
                    "tool": name, "dept": pre or "AERO", "args": args, "status": "REJECTED",
                    "result": str(e), "ms": int((time.time() - step_t0) * 1000),
                })
            except Exception as e:
                log_comms("TOOL_ERROR", f"{name}: {e}")
                notify_fn(pre or "AERO", "ERROR", str(e)[:48], latency, provider)
                _record_trace({
                    "tool": name, "dept": pre or "AERO", "args": args, "status": "ERROR",
                    "result": str(e), "ms": int((time.time() - step_t0) * 1000),
                })
                spoken_parts.append("That action didn't go through. I logged the details.")

    if calls and not any_tool_succeeded:
        raw_reply = " ".join(spoken_parts).strip() or "Could you say that again?"
    else:
        raw_reply = " ".join(spoken_parts).strip() or res["content"] or \
            ("Could you say that again?" if calls else "All done.")

    reply = _sanitize_spoken_reply(raw_reply) or "All done."

    notify_fn("AERO", "ONLINE", reply[:48], latency, provider)
    with _history_lock:
        refusal_markers = (
            "i'm sorry, but i can't help",
            "i cannot fulfill this request",
            "i am unable to help",
            "i cannot assist with that",
        )
        if my_gen == _history_gen:
            if (calls and not any_tool_succeeded) or any(m in reply.lower() for m in refusal_markers):
                # Do not poison persistent conversation history with failed tool calls or refusals
                if conversation_history and conversation_history[-1].get("role") == "user":
                    conversation_history.pop()
            else:
                conversation_history.append({"role": "assistant", "content": reply})
    log_comms("AERO", f"[{dept_used}] {reply}")
    return reply
