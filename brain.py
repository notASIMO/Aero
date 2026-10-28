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
    execute_os_tool, execute_subagent_tool,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
COMMS_LOG_FILE = os.path.join(BASE_DIR, "aero_comms_history.log")
GROQ_BASE = "https://api.groq.com/openai/v1"

# Preference order for tool-calling chat models. Only IDs that /models reports as
# available for this key are ever used; unknown extra chat models are appended last.
PREFERRED_CHAT_MODELS = (
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "llama-3.1-8b-instant",
    "qwen/qwen3-32b",
)
NON_CHAT_MARKERS = ("whisper", "guard", "tts", "orpheus", "playai", "embed",
                    "safeguard", "compound", "prompt-guard")
PREFERRED_STT_MODELS = ("whisper-large-v3-turbo", "whisper-large-v3", "distil-whisper-large-v3-en")

conversation_history: list[dict] = []
_history_lock = threading.Lock()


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
                lines = [l.rstrip("\r\n") for l in f if not l.strip().startswith("GROQ_API_KEY")]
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
        self.active_model = ""

    def invalidate(self):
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
                    self._all = [i for i in ids if i]
                    self._fetched = time.time()
                    log_comms("GROQ_MODELS", f"{len(self._all)} models visible to this key")
                else:
                    log_comms("GROQ_WARN", f"/models -> HTTP {r.status_code}: {r.text[:100]}")
            except Exception as e:
                log_comms("GROQ_WARN", f"/models failed: {e}")

    def ban(self, model: str, seconds: float):
        self._banned[model] = time.time() + seconds
        log_comms("GROQ_BAN", f"{model} sidelined for {int(seconds)}s")

    def _usable(self, model: str) -> bool:
        return self._banned.get(model, 0) <= time.time()

    def chat_models(self, key: str) -> list[str]:
        self.refresh(key)
        if self._all:
            avail = [m for m in self._all if not any(x in m.lower() for x in NON_CHAT_MARKERS)]
            ranked = [m for m in PREFERRED_CHAT_MODELS if m in avail]
            extras = [m for m in avail if m not in ranked][:2]
            order = ranked + extras
        else:
            order = list(PREFERRED_CHAT_MODELS)  # listing failed: best effort
        usable = [m for m in order if self._usable(m)]
        return usable or order[:1]

    def stt_model(self, key: str) -> str:
        self.refresh(key)
        for m in PREFERRED_STT_MODELS:
            if (not self._all or m in self._all) and self._usable(m):
                return m
        return PREFERRED_STT_MODELS[0]


MODELS = ModelRegistry()


def get_active_model_label() -> str:
    return f"GROQ // {MODELS.active_model.split('/')[-1].upper()}" if MODELS.active_model else "GROQ // AUTO"


def pick_stt_model() -> str:
    return MODELS.stt_model(get_groq_key())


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
        "description": "Browser tabs, virtual desktops, window switching, volume, brightness.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["new_tab", "close_tab", "next_tab", "prev_tab", "next_desktop",
                                                  "prev_desktop", "switch_window", "volume_up", "volume_down",
                                                  "volume_mute", "brightness_up", "brightness_down"]},
            "value": {"type": "string", "description": "Window name for switch_window, URL for new_tab, or brightness 0-100."},
        }, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "subagent",
        "description": "NOVA opens VS Code; SENTINEL runs a PowerShell command. Only on explicit request.",
        "parameters": {"type": "object", "properties": {
            "department": {"type": "string", "enum": ["NOVA", "SENTINEL"]},
            "command": {"type": "string"},
        }, "required": ["department", "command"]}}},
]

SYSTEM_PROMPT = (
    "You are AERO, Devang's real-time voice AI executive and Windows 11 computer-use agent. "
    "Reply in one or two short, natural spoken sentences (no markdown, no lists). "
    "Call a tool ONLY when Devang explicitly asks you to perform an action on the computer "
    "(play music, open/search/play a video, click something, switch tabs/windows, change volume, "
    "run code). Greetings, small talk, questions, explanations and discussion of bugs or earlier "
    "events are answered in plain text with NO tool call. "
    "Never invent tool arguments: if the request is ambiguous, ask one short clarifying question instead."
)


# ----------------------------------------------------------------------------
# LLM call with failover
# ----------------------------------------------------------------------------
_THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def _post_chat(model: str, messages: list, key: str, use_tools: bool):
    body = {"model": model, "messages": messages, "temperature": 0.3, "max_tokens": 400}
    if use_tools:
        body["tools"] = TOOLS
        body["tool_choice"] = "auto"
    return requests.post(f"{GROQ_BASE}/chat/completions",
                         headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                         json=body, timeout=10)


def _error_code(resp) -> str:
    try:
        return str(resp.json().get("error", {}).get("code", ""))
    except Exception:
        return ""


def llm_turn(messages: list, key: str) -> dict:
    """Returns {content, tool_calls, model, ms, error}. Never raises."""
    t0 = time.time()
    last_err = ""
    for use_tools in (True, False):
        for model in MODELS.chat_models(key):
            try:
                r = _post_chat(model, messages, key, use_tools)
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                log_comms("GROQ_ERR", f"{model}: {last_err}")
                continue

            if r.status_code == 200:
                try:
                    msg = r.json()["choices"][0]["message"]
                except Exception as e:
                    last_err = f"bad response shape: {e}"
                    continue
                MODELS.active_model = model
                content = _THINK_RE.sub("", msg.get("content") or "").strip()
                return {"content": content, "tool_calls": msg.get("tool_calls") or [],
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
                return {"content": "", "tool_calls": [], "model": "",
                        "ms": int((time.time() - t0) * 1000), "error": last_err}
            # 400 (e.g. tool_use_failed) and 5xx: fall through to the next model, then plain chat
    return {"content": "", "tool_calls": [], "model": "", "ms": int((time.time() - t0) * 1000), "error": last_err}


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


def _run_tool(name: str, a: dict) -> tuple[str, str, str]:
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
        if act == "click" and not _s(a.get("text")):
            raise ValueError("click needs target text")
        return "PULSE", f"ui: {act} {_s(a.get('text'))}".strip(), \
            execute_ui_click_tool(_s(a.get("text")), ordinal, act)
    if name == "os_control":
        act = _s(a.get("action"))
        if not act:
            raise ValueError("os action missing")
        return "VIBE", f"os: {act}", execute_os_tool(act, _s(a.get("value")))
    if name == "subagent":
        dept = _s(a.get("department")).upper()
        if dept not in ("NOVA", "SENTINEL") or not _s(a.get("command")):
            raise ValueError("bad subagent call")
        return dept, f"{dept.lower()}: {_s(a.get('command'))[:40]}", execute_subagent_tool(dept, _s(a.get("command")))
    raise ValueError(f"unknown tool {name}")


def process_directive(user_text: str, notify_fn, collapse_fn) -> str:
    log_comms("DEVANG", user_text)
    key = get_groq_key()
    if not key:
        msg = "Sir, please paste your gsk Groq key in the bottom-right box and press Enter."
        log_comms("AERO", msg)
        return msg

    with _history_lock:
        conversation_history.append({"role": "user", "content": user_text})
        del conversation_history[:-12]
        messages = [{"role": "system", "content": SYSTEM_PROMPT}] + list(conversation_history)

    res = llm_turn(messages, key)
    latency, provider = res["ms"], get_active_model_label()

    if res["error"] and not res["content"] and not res["tool_calls"]:
        log_comms("AERO_ERR", res["error"])
        notify_fn("ATLAS", "ERROR", "LLM unreachable", latency, "OFFLINE")
        reply = "I can't reach my language model right now, sir. Check the Groq key or your connection."
        notify_fn("AERO", "ONLINE", reply[:48], latency, "OFFLINE")
        return reply

    notify_fn("ATLAS", "DONE", f"{res['model'].split('/')[-1]} {latency}ms", latency, provider)

    spoken_parts: list[str] = []
    dept_used = "AERO"
    calls = res["tool_calls"][:3]
    if calls:
        collapsed = False
        for call in calls:
            name = (call.get("function") or {}).get("name", "")
            args = _parse_args(call)
            try:
                if not collapsed:
                    collapse_fn()
                    collapsed = True
                pre = (_s(args.get("department")).upper() if name == "subagent"
                       else {"spotify": "VIBE", "youtube": "PULSE", "ui_click": "PULSE", "os_control": "VIBE"}.get(name, "AERO"))
                notify_fn(pre or "AERO", "EXECUTING", f"{name} {_s(args.get('action'))} {_s(args.get('query') or args.get('text'))}".strip(), latency, provider)
                dept, desc, out = _run_tool(name, args)
                dept_used = dept
                notify_fn(dept, "DONE", (out or desc)[:48], latency, provider)
                log_comms(f"TOOL [{dept}]", f"{name} {json.dumps(args)} -> {out}")
                if out:
                    spoken_parts.append(out)
            except ValueError as e:
                log_comms("TOOL_REJECTED", f"{name} {args}: {e}")
            except Exception as e:
                log_comms("TOOL_ERROR", f"{name}: {e}")
                spoken_parts.append("That action failed, sir. I've logged the details.")
    reply = " ".join(spoken_parts).strip() or res["content"] or \
        ("Could you say that again, sir?" if calls else "Done, sir.")

    notify_fn("AERO", "ONLINE", reply[:48], latency, provider)
    with _history_lock:
        conversation_history.append({"role": "assistant", "content": reply})
    log_comms("AERO", f"[{dept_used}] {reply}")
    return reply
