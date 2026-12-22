"""Skydive: Freefall-inspired continuous screen + action computer-use engine for Aero.

Combines live desktop frame capture (`tools.capture_screen_b64`), Windows UIA
context (`tools.summarize_ui_context`), and Gemini Computer Use
(`gemini-2.5-computer-use-preview-10-2025` with structured JSON fallback on
`gemini-3.8-flash` / `gemini-3.7-flash`) to automate arbitrary multi-step GUI
workflows.

Safety & reliability rules
- Coordinates from the 0-999 model grid are denormalized cleanly to physical
  Win32 virtual screen bounds (`SM_XVIRTUALSCREEN..SM_CYVIRTUALSCREEN`).
- Injected mouse events carry `OUR_TAG = 0x05C7D1FE` in `dwExtraInfo`.
- Aero's own window bounds are excluded so Skydive never clicks Aero itself.
- Retry deduplication skips immediate repeated clicks within 3 px (unless
  `double_click`).
- High-risk actions (submit, delete, pay, send, passwords/credentials, or
  `safety_decision` blocked/require_confirmation) stop and ask the user.
- Esc kill-switch and optional `stop_event` are checked before/between actions.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata
from ctypes import wintypes
from typing import Any, Callable, Mapping, Sequence

import requests

import tools

IS_WIN = sys.platform == "win32"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COMMS_LOG_FILE = os.path.join(BASE_DIR, "aero_comms_history.log")
ENV_FILE = os.path.join(BASE_DIR, ".env")

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
CU_PRIMARY_MODEL = "gemini-2.5-computer-use-preview-10-2025"
CU_FALLBACK_MODELS = ("gemini-3.8-flash", "gemini-3.7-flash", "gemini-flash-latest")

GRID_SIZE = 1000
DEFAULT_SCROLL_MAGNITUDE = 300
OUR_TAG = 0x05C7D1FE
SKYDIVE_EXTRA_INFO = OUR_TAG

# Win32 constants
SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
WHEEL_DELTA = 120

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

VK_ESCAPE = 0x1B
ULONG_PTR = ctypes.c_size_t

_CU_BANNED_UNTIL: dict[str, float] = {}
_cu_ban_lock = threading.Lock()


def _cu_is_usable(model: str) -> bool:
    with _cu_ban_lock:
        return _CU_BANNED_UNTIL.get(model, 0.0) <= time.time()


def _cu_ban(model: str, seconds: float) -> None:
    with _cu_ban_lock:
        _CU_BANNED_UNTIL[model] = time.time() + float(seconds)
    log_comms("SKYDIVE", f"QUARANTINE {model} for {int(seconds)}s")


def reset_cu_bans() -> None:
    """Clear quarantined computer-use model cooldowns (useful for tests/key rotation)."""
    with _cu_ban_lock:
        _CU_BANNED_UNTIL.clear()


# ----------------------------------------------------------------------------
# Logging & API key helpers (avoid circular top-level import of brain)
# ----------------------------------------------------------------------------
def log_comms(speaker: str, text: str) -> None:
    """Append telemetry to aero_comms_history.log (delegating to brain if loaded)."""
    brain_mod = sys.modules.get("brain")
    if brain_mod is not None and hasattr(brain_mod, "log_comms"):
        try:
            brain_mod.log_comms(speaker, text)
            return
        except Exception:
            pass
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(COMMS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] [{speaker}]: {text}\n")
    except Exception:
        pass


_GEMINI_KEY_RE = re.compile(r"(AIza[0-9A-Za-z_\-]{20,})")
_GROQ_KEY_RE = re.compile(r"(gsk_[A-Za-z0-9_\-]{20,})")


def get_gemini_key() -> str:
    """Read GEMINI_API_KEY from brain, environment, or .env."""
    brain_mod = sys.modules.get("brain")
    if brain_mod is not None and hasattr(brain_mod, "get_gemini_key"):
        try:
            k = (brain_mod.get_gemini_key() or "").strip()
            if k:
                return k
        except Exception:
            pass
    env_val = os.environ.get("GEMINI_API_KEY", "").strip().strip("\"'")
    if env_val:
        return env_val
    if os.path.exists(ENV_FILE):
        try:
            raw = open(ENV_FILE, "r", encoding="utf-8-sig", errors="ignore").read()
            m_line = re.search(r"^\s*GEMINI_API_KEY\s*=\s*(.+?)\s*$", raw, re.M)
            if m_line:
                val = m_line.group(1).strip().strip("\"'")
                if val:
                    os.environ["GEMINI_API_KEY"] = val
                    return val
            m_key = _GEMINI_KEY_RE.search(raw)
            if m_key:
                os.environ["GEMINI_API_KEY"] = m_key.group(1)
                return m_key.group(1)
        except Exception:
            pass
    return ""


def get_groq_key() -> str:
    """Read GROQ_API_KEY from brain, environment, or .env for Freefall vision fallback."""
    brain_mod = sys.modules.get("brain")
    if brain_mod is not None and hasattr(brain_mod, "get_groq_key"):
        try:
            k = (brain_mod.get_groq_key() or "").strip()
            if k:
                return k
        except Exception:
            pass
    env_val = os.environ.get("GROQ_API_KEY", "").strip().strip("\"'")
    if env_val:
        return env_val
    if os.path.exists(ENV_FILE):
        try:
            raw = open(ENV_FILE, "r", encoding="utf-8-sig", errors="ignore").read()
            m_key = _GROQ_KEY_RE.search(raw)
            if m_key:
                os.environ["GROQ_API_KEY"] = m_key.group(1)
                return m_key.group(1)
        except Exception:
            pass
    return ""


# ----------------------------------------------------------------------------
# Win32 SendInput structs & virtual screen geometry
# ----------------------------------------------------------------------------
class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


_DPI_AWARE = False


def _ensure_dpi_aware() -> None:
    global _DPI_AWARE
    if _DPI_AWARE or not IS_WIN:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        _DPI_AWARE = True
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
    _DPI_AWARE = True


def _get_user32():
    if not IS_WIN:
        return None
    _ensure_dpi_aware()
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    u32.SendInput.restype = wintypes.UINT
    return u32


def get_virtual_screen_bounds() -> tuple[int, int, int, int]:
    """Return (left, top, width, height) of the Win32 virtual screen."""
    if IS_WIN:
        try:
            u32 = _get_user32()
            vx = int(u32.GetSystemMetrics(SM_XVIRTUALSCREEN))
            vy = int(u32.GetSystemMetrics(SM_YVIRTUALSCREEN))
            vw = int(u32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
            vh = int(u32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
            if vw > 0 and vh > 0:
                return vx, vy, vw, vh
            pw = int(u32.GetSystemMetrics(SM_CXSCREEN))
            ph = int(u32.GetSystemMetrics(SM_CYSCREEN))
            if pw > 0 and ph > 0:
                return 0, 0, pw, ph
        except Exception:
            pass
    return 0, 0, 1920, 1080


# ----------------------------------------------------------------------------
# Pure unit-testable coordinate, parsing & safety functions
# ----------------------------------------------------------------------------
def denormalize_coord(value: int | float, size: int, origin: int = 0) -> int:
    """Map a normalized 0-999 coordinate to `[origin, origin + size - 1]` pixels."""
    if size <= 0:
        raise ValueError(f"screen dimension must be positive, got {size}")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"invalid coordinate: {value!r}")
    clamped = max(0.0, min(float(GRID_SIZE - 1), float(value)))
    px = int((clamped / float(GRID_SIZE)) * size)
    px = max(0, min(size - 1, px))
    return int(origin) + px


def denormalize_point(
    x: int | float,
    y: int | float,
    width: int,
    height: int,
    origin_x: int = 0,
    origin_y: int = 0,
) -> tuple[int, int]:
    """Map normalized `(x, y)` on the 0-999 grid to physical pixels."""
    return denormalize_coord(x, width, origin_x), denormalize_coord(y, height, origin_y)


def clamp_to_bounds(x: int, y: int, bounds: tuple[int, int, int, int]) -> tuple[int, int]:
    """Clamp pixel `(x, y)` inside `(left, top, width, height)` desktop bounds."""
    left, top, width, height = bounds
    max_x = left + max(1, width) - 1
    max_y = top + max(1, height) - 1
    return max(left, min(max_x, int(x))), max(top, min(max_y, int(y)))


def normalize_absolute(x: float, y: float, left: int, top: int, width: int, height: int) -> tuple[int, int]:
    """Convert virtual-screen pixel `(x, y)` to Win32 SendInput `0..65535` space."""

    def axis(val: float, origin: int, span: int) -> int:
        if span <= 1:
            return 0
        scaled = round((val - origin) * 65535 / (span - 1))
        return max(0, min(65535, int(scaled)))

    return axis(x, left, width), axis(y, top, height)


def is_point_in_exclusion(
    x: int,
    y: int,
    exclusions: Sequence[tuple[int, int, int, int] | Sequence[int]],
) -> bool:
    """Return True if `(x, y)` lies inside any `[left, top, right, bottom]` exclusion rect."""
    for rect in exclusions or ():
        if len(rect) != 4:
            continue
        left, top, right, bottom = rect
        if left <= x < right and top <= y < bottom:
            return True
    return False


_SINGLE_CLICK_ACTIONS = frozenset({"click", "click_at", "right_click", "middle_click"})


def is_duplicate_click(
    action_name: str,
    x: int,
    y: int,
    prev_action: Mapping[str, Any] | None,
    tolerance_px: int = 3,
) -> bool:
    """Return True if a click immediately repeats the previous click within `tolerance_px`.

    `double_click` is intentionally exempt so deliberate double-clicks never get
    suppressed.
    """
    act = (action_name or "").strip().lower()
    if act not in _SINGLE_CLICK_ACTIONS or not isinstance(prev_action, Mapping):
        return False
    prev_act = str(prev_action.get("type") or prev_action.get("action") or "").strip().lower()
    if prev_act not in _SINGLE_CLICK_ACTIONS:
        return False
    # Clicking left vs right at the same spot is distinct unless both are same family
    if (act == "right_click") != (prev_act == "right_click"):
        return False
    if (act == "middle_click") != (prev_act == "middle_click"):
        return False
    px = prev_action.get("px") if "px" in prev_action else prev_action.get("x")
    py = prev_action.get("py") if "py" in prev_action else prev_action.get("y")
    if px is None or py is None:
        return False
    try:
        dist = math.hypot(float(x) - float(px), float(y) - float(py))
    except (TypeError, ValueError):
        return False
    return dist <= float(max(0, tolerance_px))


_ACTION_ALIASES = {
    "click": "click_at",
    "click_at": "click_at",
    "left_click": "click_at",
    "left_click_at": "click_at",
    "double_click": "double_click",
    "double_click_at": "double_click",
    "double": "double_click",
    "triple_click": "triple_click",
    "triple_click_at": "triple_click",
    "right_click": "right_click",
    "right_click_at": "right_click",
    "context_click": "right_click",
    "middle_click": "middle_click",
    "middle_click_at": "middle_click",
    "mouse_down": "mouse_down",
    "mouse_up": "mouse_up",
    "move": "move",
    "hover": "move",
    "hover_at": "move",
    "mouse_move": "move",
    "drag": "drag_and_drop",
    "drag_and_drop": "drag_and_drop",
    "scroll": "scroll_at",
    "scroll_at": "scroll_at",
    "scroll_document": "scroll_at",
    "type": "type_text",
    "type_text": "type_text",
    "type_text_at": "type_text",
    "hotkey": "key_combination",
    "key_combination": "key_combination",
    "press_key": "key_combination",
    "key_down": "key_down",
    "hold_key": "key_down",
    "key_up": "key_up",
    "release_key": "key_up",
    "wait": "wait",
    "wait_5_seconds": "wait",
    "done": "done",
    "finish": "done",
    "complete": "done",
}


def _normalize_action_dict(raw_name: str, raw_args: Mapping[str, Any] | None) -> dict[str, Any]:
    data = dict(raw_args or {})
    canon = _ACTION_ALIASES.get((raw_name or "").strip().lower(), (raw_name or "").strip().lower())
    out: dict[str, Any] = dict(data)
    out["type"] = canon
    if (raw_name or "").strip().lower() == "wait_5_seconds" and "seconds" not in out:
        out["seconds"] = 5
    if canon == "key_combination" and "keys" not in out and "key" in out:
        out["keys"] = out["key"]
    return out


def _strip_json_fences(raw: str) -> str:
    txt = (raw or "").strip()
    m = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", txt, re.S | re.I)
    return m.group(1).strip() if m else txt


def _parse_json_actions_text(raw_text: str) -> tuple[list[dict[str, Any]], str] | None:
    cleaned = _strip_json_fences(raw_text)
    if not cleaned or cleaned[0] not in "{[":
        return None
    try:
        parsed = json.loads(cleaned)
    except Exception:
        return None

    actions: list[dict[str, Any]] = []
    summary = ""
    if isinstance(parsed, dict):
        summary = str(parsed.get("summary") or parsed.get("message") or "").strip()
        raw_list = parsed.get("actions")
        if isinstance(raw_list, list):
            for item in raw_list:
                if isinstance(item, Mapping):
                    act_name = str(item.get("type") or item.get("action") or item.get("name") or "")
                    args = item.get("args") if isinstance(item.get("args"), Mapping) else item
                    actions.append(_normalize_action_dict(act_name, args))
        elif "type" in parsed or "action" in parsed or "name" in parsed:
            act_name = str(parsed.get("type") or parsed.get("action") or parsed.get("name") or "")
            args = parsed.get("args") if isinstance(parsed.get("args"), Mapping) else parsed
            actions.append(_normalize_action_dict(act_name, args))
        elif summary:
            actions.append({"type": "done", "summary": summary})
    elif isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, Mapping):
                act_name = str(item.get("type") or item.get("action") or item.get("name") or "")
                args = item.get("args") if isinstance(item.get("args"), Mapping) else item
                actions.append(_normalize_action_dict(act_name, args))
    if not summary:
        for act in actions:
            if act.get("type") == "done" and act.get("summary"):
                summary = str(act["summary"]).strip()
                break
    return actions, summary


def parse_cu_actions(response_data: dict | list | str) -> tuple[list[dict[str, Any]], str]:
    """Parse Gemini `generateContent` responses or structured JSON into normalized action dicts.

    Returns `(actions, text_summary)`.
    """
    if isinstance(response_data, str):
        parsed = _parse_json_actions_text(response_data)
        if parsed is not None:
            return parsed
        clean = response_data.strip()
        return ([{"type": "done", "summary": clean}], clean) if clean else ([], "")

    if isinstance(response_data, list):
        actions = []
        for item in response_data:
            if isinstance(item, Mapping):
                act_name = str(item.get("type") or item.get("action") or item.get("name") or "")
                args = item.get("args") if isinstance(item.get("args"), Mapping) else item
                actions.append(_normalize_action_dict(act_name, args))
        return actions, ""

    if not isinstance(response_data, Mapping):
        return [], ""

    if "candidates" not in response_data:
        parsed = _parse_json_actions_text(json.dumps(response_data))
        return parsed if parsed is not None else ([], "")

    actions: list[dict[str, Any]] = []
    text_chunks: list[str] = []
    summary = ""
    for cand in response_data.get("candidates") or ():
        content = cand.get("content") or {}
        for part in content.get("parts") or ():
            if not isinstance(part, Mapping) or part.get("thought"):
                continue
            fc = part.get("functionCall") or part.get("function_call")
            if isinstance(fc, Mapping):
                actions.append(_normalize_action_dict(str(fc.get("name") or ""), fc.get("args")))
                continue
            txt = part.get("text")
            if isinstance(txt, str) and txt.strip():
                parsed_txt = _parse_json_actions_text(txt)
                if parsed_txt is not None:
                    p_acts, p_sum = parsed_txt
                    actions.extend(p_acts)
                    if p_sum:
                        summary = p_sum
                else:
                    text_chunks.append(txt.strip())

    combined_text = summary or " ".join(text_chunks).strip()
    if not actions and combined_text:
        actions.append({"type": "done", "summary": combined_text})
    return actions, combined_text


# ----------------------------------------------------------------------------
# Safety & confirmation gates
# ----------------------------------------------------------------------------
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_PASSWORD_RE = re.compile(
    r"\b(password|passcode|pin\s*code|cvv|cvc|credit\s*card|card\s*number|ssn|secret\s*key|api\s*key)\b",
    re.I,
)
_RISKY_VERB_RE = re.compile(
    r"\b(submit|delete|remove\s+forever|erase|format|pay|purchase|checkout|buy\s+now|"
    r"place\s+order|transfer\s+money|send|confirm\s+payment|confirm\s+order|uninstall)\b",
    re.I,
)
_BACKOUT_RE = re.compile(
    r"^(?:cancel|close|dismiss|no|not now|don'?t save|skip|back|never\s*mind|maybe\s*later)$",
    re.I,
)
_DANGEROUS_TEXT_RE = re.compile(
    r"(rm\s+-[a-z]*[rf]|remove-item\b|\bformat\s+[a-z]:|\bdiskpart\b|"
    r"\bstop-computer\b|\brestart-computer\b|\bshutdown\s+/[sr]|reg\s+delete\b|"
    r"\btaskkill\b|\biex\b|\binvoke-expression\b|(?:^|\s)-enc(?:odedcommand)?\b|"
    r"\bdel\b(?=\s+(?:/[a-z]|-|[a-z]:|\\|\*|\"))|\berase\b\s+(?:/[a-z]|[a-z]:|\\|\*)|\brmdir\b)",
    re.I,
)
_CLOSE_GOAL_RE = re.compile(r"\b(close|quit|exit|shut\s*down)\b", re.I)

_DANGEROUS_HOTKEYS = (
    {"shift", "delete"},
    {"ctrl", "shift", "delete"},
)
_CLOSE_HOTKEYS = (
    {"alt", "f4"},
    {"ctrl", "q"},
    {"ctrl", "shift", "w"},
)


def _norm_safety_label(text: str) -> str:
    """Normalize UI/metadata text: NFKC, strip invisible marks, replace _/- with spaces."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = _INVISIBLE_RE.sub("", s)
    s = s.replace("_", " ").replace("-", " ")
    return re.sub(r"\s+", " ", s).strip()


def _norm_shell_text(text: str) -> str:
    """Normalize shell command text while preserving flags (`-`) and catching `^`/`` ` `` obfuscation."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = _INVISIBLE_RE.sub("", s)
    s = s.replace("^", "").replace("`", "")
    return re.sub(r"\s+", " ", s).strip()


def check_action_safety(
    action: Mapping[str, Any],
    target_element: Mapping[str, Any] | None = None,
    goal: str = "",
) -> tuple[bool, str]:
    """Evaluate Freefall-style safety gates on a parsed computer-use action.

    Returns `(allowed, spoken_question_or_reason)`. When `allowed` is False,
    the caller MUST NOT inject the action and should return the spoken message.
    """
    act = str(action.get("type") or action.get("action") or "").strip().lower()

    # 1. Explicit Gemini Computer Use safety_decision
    safety = action.get("safety_decision")
    if isinstance(safety, Mapping):
        decision = str(safety.get("decision") or "").strip().lower()
        explanation = str(safety.get("explanation") or "").strip()
        if decision == "blocked":
            msg = f"I blocked that {act} step: {explanation}." if explanation else f"I blocked that {act} step for safety, sir."
            return False, msg
        if decision == "require_confirmation":
            msg = (
                f"Confirmation required before {act}: {explanation}. Should I go ahead, sir?"
                if explanation
                else f"Confirmation required before {act}. Should I proceed, sir?"
            )
            return False, msg

    # 2. Target UI element metadata (from live UIA element under target coordinates or focus)
    raw_elem_name = str((target_element or {}).get("name") or "").strip()
    elem_name = _norm_safety_label(raw_elem_name)
    elem_type = str((target_element or {}).get("type") or "").strip().lower()
    if target_element and target_element.get("is_password"):
        return False, "That looks like a password field, sir. Please enter it yourself or confirm if you want me to proceed."
    if elem_name and _PASSWORD_RE.search(elem_name):
        return False, f"'{raw_elem_name[:40]}' looks like a sensitive credential field. Please confirm if you want me to proceed, sir."

    # Check action metadata (intent / label / explanation / target)
    raw_meta = " ".join(
        str(action.get(k) or "")
        for k in ("intent", "label", "target", "explanation", "reason")
    ).strip()
    meta_text = _norm_safety_label(raw_meta)
    if meta_text and _PASSWORD_RE.search(meta_text):
        return False, "That step touches a password or payment credential, sir. Please confirm before I continue."

    # 3. High-risk button / form clicks, drags, or Enter/Space submission (unconditional risky-verb check!)
    presses_enter = bool(action.get("press_enter"))
    triggers_focused = False
    if act == "key_combination":
        raw_keys = action.get("keys")
        raw_parts = raw_keys.split("+") if isinstance(raw_keys, str) else list(raw_keys or [])
        norm_key_set = {normalize_key_name(str(p)) or str(p).strip().lower() for p in raw_parts if str(p).strip()}
        triggers_focused = bool(norm_key_set & {"enter", "space"})
    else:
        norm_key_set = set()

    if act in ("click_at", "double_click", "triple_click", "right_click", "mouse_down", "drag_and_drop") or presses_enter or triggers_focused:
        if elem_name and _RISKY_VERB_RE.search(elem_name):
            return False, f"I'm about to activate '{raw_elem_name[:45]}' — should I go ahead, sir?"
        if meta_text and _RISKY_VERB_RE.search(meta_text) and not _BACKOUT_RE.fullmatch(meta_text):
            return False, f"Confirmation needed before '{raw_meta[:55]}' — should I proceed, sir?"
    elif act == "key_combination" and meta_text and _RISKY_VERB_RE.search(meta_text) and not _BACKOUT_RE.fullmatch(meta_text):
        return False, f"Confirmation needed before '{raw_meta[:55]}' — should I proceed, sir?"

    # 4. Typing checks: normalized dangerous shell text or password-context typing
    if act == "type_text":
        txt = _norm_shell_text(str(action.get("text") or ""))
        txt_spaced = txt.replace("-", " ").replace("_", " ")
        if _DANGEROUS_TEXT_RE.search(txt) or (elem_name and _PASSWORD_RE.search(elem_name)) or (
            "edit" in elem_type and _PASSWORD_RE.search(txt_spaced)
        ):
            if _DANGEROUS_TEXT_RE.search(txt):
                return False, "I paused before typing a destructive system command. Should I run it anyway, sir?"
            return False, f"'{raw_elem_name[:40] or 'This field'}' asks for a password or secret. Please confirm before I type into it, sir."

    # 5. Dangerous & window-close key combinations (normalized tokens + subset match)
    if act in ("key_combination", "key_down"):
        if act == "key_down":
            rk = str(action.get("key") or action.get("keys") or "").strip()
            norm_key_set = {normalize_key_name(rk) or rk.lower()} if rk else set()
        if any(combo <= norm_key_set for combo in _DANGEROUS_HOTKEYS):
            return False, "I paused before pressing a permanent delete shortcut. Should I proceed, sir?"
        if any(combo <= norm_key_set for combo in _CLOSE_HOTKEYS) and not _CLOSE_GOAL_RE.search(str(goal or "")):
            return False, "I paused before pressing a close/quit shortcut. Should I proceed, sir?"

    return True, ""


# ----------------------------------------------------------------------------
# Key normalization + Win32 SendInput mouse/key injection
# ----------------------------------------------------------------------------
_VK_EXTRA = {
    ";": 0xBA, "semicolon": 0xBA,
    "'": 0xDE, "apostrophe": 0xDE,
    "[": 0xDB, "bracketleft": 0xDB,
    "]": 0xDD, "bracketright": 0xDD,
    "`": 0xC0, "grave": 0xC0,
    "\\": 0xDC, "backslash": 0xDC,
}
_EXTENDED_VK_CODES = frozenset({
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28,
    0x2C, 0x2D, 0x2E, 0x5B, 0x5C, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB3,
})

_KEY_MAP = {
    "control": "ctrl", "control_l": "ctrl", "control_r": "ctrl", "ctrl_l": "ctrl", "ctrl_r": "ctrl", "ctrl": "ctrl",
    "shift": "shift", "shift_l": "shift", "shift_r": "shift",
    "alt": "alt", "alt_l": "alt", "alt_r": "alt", "option": "alt", "option_l": "alt", "option_r": "alt",
    "super": "win", "super_l": "win", "super_r": "win", "meta": "win", "meta_l": "win", "cmd": "win", "win": "win",
    "return": "enter", "kp_enter": "enter", "enter": "enter", "linefeed": "enter",
    "escape": "esc", "esc": "esc",
    "backspace": "back", "back": "back",
    "delete": "delete", "del": "delete", "forwarddelete": "delete",
    "tab": "tab", "space": "space", "spacebar": "space", " ": "space",
    "arrow_left": "left", "arrowleft": "left", "left": "left",
    "arrow_right": "right", "arrowright": "right", "right": "right",
    "arrow_up": "up", "arrowup": "up", "up": "up",
    "arrow_down": "down", "arrowdown": "down", "down": "down",
    "page_up": "pgup", "pageup": "pgup", "prior": "pgup", "pgup": "pgup",
    "page_down": "pgdn", "pagedown": "pgdn", "next": "pgdn", "pgdn": "pgdn",
    "home": "home", "end": "end", "insert": "insert", "caps_lock": "capslock", "capslock": "capslock",
    "print": "printscreen", "printscreen": "printscreen",
    "plus": "plus", "equal": "=", "minus": "-", "slash": "/", "comma": ",", "period": ".",
    "semicolon": ";", "apostrophe": "'", "bracketleft": "[", "bracketright": "]", "grave": "`",
    "audio_raise_volume": "volup", "audio_lower_volume": "voldown", "audio_mute": "mute",
}


def normalize_key_name(raw: str) -> str | None:
    """Normalize Gemini / X11 / Playwright key names into canonical VK key names."""
    if not isinstance(raw, str):
        return None
    if raw == " ":
        return "space"
    tok = raw.strip().lower()
    if not tok:
        return None
    mapped = _KEY_MAP.get(tok, tok)
    if mapped in tools.VK or mapped in _VK_EXTRA:
        return mapped
    return None


def _vk_for_key(canon: str) -> int | None:
    if canon in tools.VK:
        return int(tools.VK[canon])
    return _VK_EXTRA.get(canon)


def _send_inputs(inputs: list[_INPUT]) -> None:
    if not IS_WIN or not inputs:
        return
    u32 = _get_user32()
    arr = (_INPUT * len(inputs))(*inputs)
    sent = u32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
    if sent != len(inputs):
        err = ctypes.get_last_error()
        raise OSError(err or 1, f"SendInput injected {sent}/{len(inputs)} events (UIPI or desktop locked)")


def _send_mouse_inputs(inputs: list[_INPUT]) -> None:
    _send_inputs(inputs)


def _make_mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> _INPUT:
    inp = _INPUT()
    inp.type = INPUT_MOUSE
    inp.mi = _MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, OUR_TAG)
    return inp


def _make_key_input(vk: int, up: bool = False) -> _INPUT:
    scan = 0
    if IS_WIN:
        try:
            scan = int(_get_user32().MapVirtualKeyW(vk, 0)) & 0xFF
        except Exception:
            scan = 0
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in _EXTENDED_VK_CODES:
        flags |= KEYEVENTF_EXTENDEDKEY
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki = _KEYBDINPUT(vk, scan, flags, 0, OUR_TAG)
    return inp


def _inject_key_event(canon_key: str, up: bool = False) -> None:
    vk = _vk_for_key(canon_key)
    if vk is None:
        raise ValueError(f"unavailable key: {canon_key!r}")
    _send_inputs([_make_key_input(vk, up=up)])


def _inject_key_combo(mapped_keys: list[str]) -> None:
    if all(k in tools.VK for k in mapped_keys):
        tools.press(*mapped_keys)
        return
    vks = [_vk_for_key(k) for k in mapped_keys]
    if any(v is None for v in vks):
        raise ValueError(f"unsupported key in combo: {mapped_keys!r}")
    inputs = [_make_key_input(int(v), up=False) for v in vks if v is not None]
    inputs.extend(_make_key_input(int(v), up=True) for v in reversed(vks) if v is not None)
    _send_inputs(inputs)


def _move_mouse_input(x: int, y: int, bounds: tuple[int, int, int, int]) -> _INPUT:
    vx, vy, vw, vh = bounds
    cx, cy = clamp_to_bounds(x, y, bounds)
    nx, ny = normalize_absolute(cx, cy, vx, vy, vw, vh)
    return _make_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)


_BUTTON_DOWN_FLAGS = {
    "left": MOUSEEVENTF_LEFTDOWN,
    "right": MOUSEEVENTF_RIGHTDOWN,
    "middle": MOUSEEVENTF_MIDDLEDOWN,
}
_BUTTON_UP_FLAGS = {
    "left": MOUSEEVENTF_LEFTUP,
    "right": MOUSEEVENTF_RIGHTUP,
    "middle": MOUSEEVENTF_MIDDLEUP,
}


def _inject_mouse_button(
    button: str,
    down: bool,
    x: int | None = None,
    y: int | None = None,
    bounds: tuple[int, int, int, int] | None = None,
) -> None:
    btn = button if button in _BUTTON_DOWN_FLAGS else "left"
    flag = _BUTTON_DOWN_FLAGS[btn] if down else _BUTTON_UP_FLAGS[btn]
    inputs: list[_INPUT] = []
    if x is not None and y is not None and bounds is not None:
        inputs.append(_move_mouse_input(x, y, bounds))
    inputs.append(_make_mouse_input(flag))
    _send_inputs(inputs)


def _inject_click(x: int, y: int, bounds: tuple[int, int, int, int], button: str = "left", clicks: int = 1) -> None:
    btn = button if button in _BUTTON_DOWN_FLAGS else "left"
    down_flag, up_flag = _BUTTON_DOWN_FLAGS[btn], _BUTTON_UP_FLAGS[btn]
    _send_mouse_inputs([_move_mouse_input(x, y, bounds)])
    time.sleep(0.02)
    for i in range(clicks):
        _send_mouse_inputs([_make_mouse_input(down_flag), _make_mouse_input(up_flag)])
        if i + 1 < clicks:
            time.sleep(0.05)


def _inject_drag(
    sx: int,
    sy: int,
    ex: int,
    ey: int,
    bounds: tuple[int, int, int, int],
    stop_event=None,
) -> bool:
    """Smoothly drag from (sx, sy) to (ex, ey). Returns False if aborted mid-drag."""
    _send_mouse_inputs([_move_mouse_input(sx, sy, bounds), _make_mouse_input(MOUSEEVENTF_LEFTDOWN)])
    steps = 8
    try:
        for i in range(1, steps + 1):
            if _is_aborted(stop_event):
                return False
            t = i / float(steps)
            ix = int(round(sx + (ex - sx) * t))
            iy = int(round(sy + (ey - sy) * t))
            _send_mouse_inputs([_move_mouse_input(ix, iy, bounds)])
            time.sleep(0.015)
    finally:
        # Always release left mouse button on exit/abort so pointer never sticks down
        _send_mouse_inputs([_make_mouse_input(MOUSEEVENTF_LEFTUP)])
    return True


def _inject_scroll(x: int, y: int, direction: str, magnitude: float, bounds: tuple[int, int, int, int]) -> None:
    notches = max(1, min(12, int(round(abs(float(magnitude)) / 100.0))))
    delta = notches * WHEEL_DELTA
    inputs = [_move_mouse_input(x, y, bounds)]
    d = (direction or "down").strip().lower()
    if d == "down":
        inputs.append(_make_mouse_input(MOUSEEVENTF_WHEEL, data=-delta))
    elif d == "up":
        inputs.append(_make_mouse_input(MOUSEEVENTF_WHEEL, data=delta))
    elif d == "right":
        inputs.append(_make_mouse_input(MOUSEEVENTF_HWHEEL, data=delta))
    elif d == "left":
        inputs.append(_make_mouse_input(MOUSEEVENTF_HWHEEL, data=-delta))
    _send_mouse_inputs(inputs)


# ----------------------------------------------------------------------------
# Kill-switch & exclusion / UIA helpers
# ----------------------------------------------------------------------------
def _clear_esc_latch() -> None:
    if IS_WIN:
        try:
            ctypes.windll.user32.GetAsyncKeyState(VK_ESCAPE)
        except Exception:
            pass


def is_esc_pressed() -> bool:
    """Return True if the physical Escape key is currently held or newly pressed."""
    if not IS_WIN:
        return False
    try:
        state = int(ctypes.windll.user32.GetAsyncKeyState(VK_ESCAPE))
        return bool(state & 0x8001)
    except Exception:
        return False


def _is_aborted(stop_event=None) -> bool:
    if stop_event is not None and stop_event.is_set():
        return True
    return is_esc_pressed()


def get_aero_exclusion_rects() -> list[tuple[int, int, int, int]]:
    """Return screen rectangles `[left, top, right, bottom]` of visible Aero windows."""
    if not IS_WIN:
        return []
    rects: list[tuple[int, int, int, int]] = []
    u32 = ctypes.windll.user32
    my_pid = os.getpid()
    try:
        windows = tools.list_top_windows()
    except Exception:
        windows = []
    for w in windows:
        if w.get("cloaked"):
            continue
        hwnd = w.get("hwnd")
        title = (w.get("title") or "").lower()
        if not hwnd or u32.IsIconic(hwnd):
            continue
        if "aeroos" not in title and w.get("pid") != my_pid:
            continue
        if not title:
            continue
        rc = wintypes.RECT()
        if u32.GetWindowRect(hwnd, ctypes.byref(rc)):
            if rc.right > rc.left and rc.bottom > rc.top:
                rects.append((int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)))
    return rects


def _read_uia_ctrl_meta(ctrl) -> dict[str, Any] | None:
    if ctrl is None:
        return None
    try:
        nm = str(getattr(ctrl, "Name", "") or "").strip()
        ct = str(getattr(ctrl, "ControlTypeName", "") or "").strip()
        is_pw = bool(getattr(ctrl, "IsPassword", False))
        return {"name": nm, "type": ct, "is_password": is_pw}
    except Exception:
        return None


def _element_at_point(x: int, y: int, ui_elements: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Return the smallest UIA element bounding `(x, y)` for safety grounding."""
    best: Mapping[str, Any] | None = None
    best_area = float("inf")
    for el in ui_elements:
        rect = el.get("rect")
        if not rect or len(rect) != 4:
            continue
        l, t, r, b = rect
        if l <= x < r and t <= y < b:
            area = max(1, (r - l) * (b - t))
            if area < best_area:
                best_area = area
                best = el
    if best is not None and "is_password" not in best and best.get("ctrl") is not None:
        try:
            is_pw = bool(getattr(best["ctrl"], "IsPassword", False))
            if is_pw:
                return {**best, "is_password": True}
        except Exception:
            pass
    return best


def _inspect_target_context(
    x: int | None,
    y: int | None,
    ui_elements: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Inspect live UIA control at `(x, y)` (including unnamed password boxes) or currently focused control."""
    el = _element_at_point(x, y, ui_elements) if (x is not None and y is not None) else None
    if tools.HAS_UIA and tools.auto is not None:
        try:
            if x is not None and y is not None:
                live_ctrl = tools.auto.ControlFromPoint(int(x), int(y))
                live_meta = _read_uia_ctrl_meta(live_ctrl)
                if live_meta:
                    if el is None:
                        return live_meta
                    if live_meta.get("is_password") and not el.get("is_password"):
                        return {**el, "is_password": True}
                    if not el.get("name") and live_meta.get("name"):
                        return {**el, **live_meta}
            else:
                focused = tools.auto.GetFocusedControl()
                focus_meta = _read_uia_ctrl_meta(focused)
                if focus_meta:
                    return focus_meta
        except Exception:
            pass
    return el


def _resolve_xy(
    action: Mapping[str, Any],
    shot_w: int,
    shot_h: int,
    vbounds: tuple[int, int, int, int],
    x_key: str = "x",
    y_key: str = "y",
) -> tuple[int, int] | None:
    if x_key not in action or y_key not in action:
        return None
    vx, vy, vw, vh = vbounds
    # If capture matches virtual screen (single-monitor), denormalize directly onto virtual bounds.
    # On multi-monitor where capture_screen_b64 captures primary monitor (0, 0, shot_w, shot_h), map onto primary bounds.
    if shot_w > 0 and shot_h > 0 and (shot_w != vw or shot_h != vh):
        ox, oy, w, h = 0, 0, shot_w, shot_h
    else:
        ox, oy, w, h = vx, vy, vw, vh
    try:
        px, py = denormalize_point(action[x_key], action[y_key], w, h, ox, oy)
    except ValueError:
        return None
    return clamp_to_bounds(px, py, vbounds)


# ----------------------------------------------------------------------------
# Gemini request builders
# ----------------------------------------------------------------------------
_CU_SYSTEM_PROMPT = (
    "You are Skydive, Aero's visual Windows 11 desktop automation agent. "
    "Complete the user's goal step-by-step using the live screenshot (0-999 normalized coordinate grid). "
    "Prefer one decisive action or a short clean sequence per step. "
    "Never click inside Aero's own overlay/pill exclusion bounds. "
    "If a step requires submitting a form, deleting data, paying/purchasing, sending a message/email, "
    "or entering a password/credential, set safety_decision={'decision':'require_confirmation','explanation':'...'} "
    "or stop and ask for confirmation."
)

_DONE_TOOL_DECL = {
    "name": "done",
    "description": "Call when the user's goal is fully completed or cannot proceed without user input.",
    "parameters": {
        "type": "object",
        "properties": {"summary": {"type": "string", "description": "Short 1-sentence spoken summary."}},
        "required": ["summary"],
    },
}

_JSON_SYSTEM_PROMPT = (
    "You are Skydive, Aero's visual Windows 11 desktop automation agent.\n"
    "Look at the screenshot (normalized 0-999 grid: x=0 left..999 right, y=0 top..999 bottom) and reply with JSON ONLY:\n"
    '{"thought": "brief reason", "actions": [{"type": "...", ...}]}\n'
    "Allowed action types:\n"
    '- {"type": "click_at", "x": 500, "y": 500, "label": "button name"}\n'
    '- {"type": "double_click", "x": 500, "y": 500}\n'
    '- {"type": "triple_click", "x": 500, "y": 500}\n'
    '- {"type": "right_click", "x": 500, "y": 500}\n'
    '- {"type": "mouse_down", "x": 500, "y": 500, "button": "left"}\n'
    '- {"type": "mouse_up", "x": 500, "y": 500, "button": "left"}\n'
    '- {"type": "move", "x": 500, "y": 500}\n'
    '- {"type": "drag_and_drop", "start_x": 100, "start_y": 100, "end_x": 400, "end_y": 400}\n'
    '- {"type": "scroll_at", "x": 500, "y": 500, "direction": "down|up|left|right", "magnitude": 300}\n'
    '- {"type": "type_text", "text": "hello", "x": 500, "y": 500, "clear_before_typing": false, "press_enter": false}\n'
    '- {"type": "key_combination", "keys": "ctrl+s"}\n'
    '- {"type": "key_down", "key": "shift"}\n'
    '- {"type": "key_up", "key": "shift"}\n'
    '- {"type": "wait", "seconds": 1}\n'
    '- {"type": "done", "summary": "One crisp spoken sentence describing the result."}\n'
    "If any action would submit, delete, pay, send, or enter a password/secret, include "
    '"safety_decision": {"decision": "require_confirmation", "explanation": "why"}.'
)


def _gemini_gen_config(model: str, max_tokens: int = 1024, *, json_mode: bool = False) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "temperature": 0.2,
        "maxOutputTokens": max_tokens + 2048,
    }
    if json_mode:
        cfg["responseMimeType"] = "application/json"
    m = (model or "").lower()
    if "gemini-3.8" in m or "gemini-4" in m:
        cfg["thinkingConfig"] = {"thinkingLevel": "low"}
    elif "gemini-3." in m:
        cfg["thinkingConfig"] = {"thinkingLevel": "minimal"}
    elif "gemini-2.5" in m:
        cfg["thinkingConfig"] = {"thinkingBudget": 1024}
    return cfg


def _post_gemini_with_thinking_retry(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: int = 18,
):
    r = requests.post(url, headers=headers, json=payload, timeout=timeout)
    if r.status_code == 400 and "thinkingConfig" in payload.get("generationConfig", {}):
        retry_payload = {
            **payload,
            "generationConfig": {k: v for k, v in payload["generationConfig"].items() if k != "thinkingConfig"},
        }
        r = requests.post(url, headers=headers, json=retry_payload, timeout=timeout)
    return r


def _request_groq_cu_step(prompt: str, b64_jpeg: str, groq_key: str) -> tuple[list[dict[str, Any]], str, str]:
    """Query Groq multimodal vision models for Freefall/Skydive JSON action steps without Gemini quota."""
    brain_mod = sys.modules.get("brain")
    if brain_mod is None:
        try:
            import brain as brain_mod  # type: ignore
        except Exception:
            brain_mod = None
    if brain_mod is not None and hasattr(brain_mod, "_pick_vision_models"):
        vis_models = [m for m in brain_mod._pick_vision_models(groq_key) if _cu_is_usable(m)]
    else:
        vis_models = [
            m for m in ("meta-llama/llama-4-scout-17b-16e-instruct", "meta-llama/llama-4-maverick-17b-128e-instruct")
            if _cu_is_usable(m)
        ]
    if not vis_models:
        return [], "", "No Groq vision model available."

    last_err = ""
    for model in vis_models:
        body: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": _JSON_SYSTEM_PROMPT},
                {"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_jpeg}"}},
                ]},
            ],
            "temperature": 0.15,
            "max_tokens": 480,
            "response_format": {"type": "json_object"},
        }
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                json=body,
                timeout=14,
            )
            if r.status_code == 400 and ("response_format" in (r.text or "").lower() or "json_object" in (r.text or "").lower()):
                body.pop("response_format", None)
                r = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                    json=body,
                    timeout=14,
                )
            if r.status_code == 200:
                txt = (r.json()["choices"][0]["message"].get("content") or "").strip()
                parsed = _parse_json_actions_text(txt)
                if parsed is not None:
                    acts, summary = parsed
                    if acts or summary:
                        return acts, summary, ""
                last_err = f"non-JSON vision reply from {model}: {txt[:90]}"
                log_comms("SKYDIVE", f"groq:{model} {last_err}")
                continue
            last_err = f"HTTP {r.status_code}: {r.text[:120]}"
            log_comms("SKYDIVE", f"groq:{model} {last_err}")
            if r.status_code in (403, 404):
                _cu_ban(model, 3600)
            elif r.status_code == 429:
                _cu_ban(model, 45)
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            log_comms("SKYDIVE", f"groq:{model} error: {last_err}")
    return [], "", last_err or "Groq vision could not respond."


def _request_cu_step(
    prompt: str,
    b64_jpeg: str,
    gemini_key: str,
    groq_key: str = "",
) -> tuple[list[dict[str, Any]], str, str]:
    """Query Gemini Computer Use / Flash models or Groq multimodal vision fallback.

    Returns `(actions, text_summary, error_msg)`.
    """
    if not gemini_key:
        if groq_key:
            return _request_groq_cu_step(prompt, b64_jpeg, groq_key)
        return [], "", "No Gemini or Groq vision key configured."

    headers = {"x-goog-api-key": gemini_key, "Content-Type": "application/json"}

    # 1. Primary native computerUse model (skipped if quarantined after 404/403/429)
    if _cu_is_usable(CU_PRIMARY_MODEL):
        for include_done_decl in (True, False):
            tools_cfg: list[dict[str, Any]] = [{"computerUse": {"environment": "ENVIRONMENT_DESKTOP"}}]
            if include_done_decl:
                tools_cfg.append({"functionDeclarations": [_DONE_TOOL_DECL]})
            payload = {
                "systemInstruction": {"parts": [{"text": _CU_SYSTEM_PROMPT}]},
                "contents": [{
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {"inlineData": {"mimeType": "image/jpeg", "data": b64_jpeg}},
                    ],
                }],
                "tools": tools_cfg,
                "generationConfig": _gemini_gen_config(CU_PRIMARY_MODEL, 1024, json_mode=False),
            }
            try:
                r = _post_gemini_with_thinking_retry(
                    f"{GEMINI_BASE}/models/{CU_PRIMARY_MODEL}:generateContent",
                    headers,
                    payload,
                    timeout=18,
                )
                if r.status_code == 200:
                    acts, summary = parse_cu_actions(r.json())
                    return acts, summary, ""
                log_comms("SKYDIVE", f"{CU_PRIMARY_MODEL} HTTP {r.status_code}: {r.text[:120]}")
                if r.status_code in (403, 404):
                    _cu_ban(CU_PRIMARY_MODEL, 3600)
                    break
                if r.status_code == 429:
                    _cu_ban(CU_PRIMARY_MODEL, 45)
                    break
                if r.status_code == 400 and include_done_decl:
                    continue
                break
            except Exception as e:
                log_comms("SKYDIVE", f"{CU_PRIMARY_MODEL} error: {type(e).__name__}: {e}")
                break

    # 2. Structured JSON fallback on Flash models
    last_err = ""
    for model in CU_FALLBACK_MODELS:
        if not _cu_is_usable(model):
            continue
        payload = {
            "systemInstruction": {"parts": [{"text": _JSON_SYSTEM_PROMPT}]},
            "contents": [{
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {"inlineData": {"mimeType": "image/jpeg", "data": b64_jpeg}},
                ],
            }],
            "generationConfig": _gemini_gen_config(model, 1024, json_mode=True),
        }
        try:
            r = _post_gemini_with_thinking_retry(
                f"{GEMINI_BASE}/models/{model}:generateContent",
                headers,
                payload,
                timeout=18,
            )
            if r.status_code == 200:
                acts, summary = parse_cu_actions(r.json())
                return acts, summary, ""
            last_err = f"HTTP {r.status_code}: {r.text[:120]}"
            log_comms("SKYDIVE", f"{model} {last_err}")
            if r.status_code in (403, 404):
                _cu_ban(model, 3600)
            elif r.status_code == 429:
                _cu_ban(model, 45)
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            log_comms("SKYDIVE", f"{model} error: {last_err}")
    if groq_key:
        log_comms("SKYDIVE", f"Gemini CU unavailable ({last_err or 'failed'}); failing over to Groq vision.")
        acts, summary, g_err = _request_groq_cu_step(prompt, b64_jpeg, groq_key)
        if acts or summary or not g_err:
            return acts, summary, g_err
        last_err = f"{last_err}; groq: {g_err}" if last_err else g_err
    return [], "", last_err or "Skydive could not reach Gemini or Groq."


# ----------------------------------------------------------------------------
# Continuous Skydive execution loop
# ----------------------------------------------------------------------------
def _emit_status(status_cb: Callable[..., Any] | None, msg: str) -> None:
    if not callable(status_cb):
        return
    try:
        status_cb(msg)
    except Exception:
        pass


_COORD_KEYS = ("x", "y", "start_x", "start_y", "end_x", "end_y", "destination_x", "destination_y")


def _quantize_step_sig(actions: Sequence[Mapping[str, Any]]) -> str:
    """Canonical quantized signature (8-grid coords) so 1-3px jitter still triggers loop detection."""
    norm_list = []
    for act in actions:
        item = {}
        for k, v in act.items():
            if k in _COORD_KEYS and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                item[k] = int(round(float(v) / 8.0) * 8)
            else:
                item[k] = v
        norm_list.append(item)
    return json.dumps(norm_list, sort_keys=True, default=str)


def _plans_match_within_jitter(
    prev_actions: Sequence[Mapping[str, Any]] | None,
    actions: Sequence[Mapping[str, Any]],
    tol: float = 8.0,
) -> bool:
    """Return True if two step plans match in structure/args within `tol` grid units on coordinates."""
    if not prev_actions or len(prev_actions) != len(actions):
        return False
    for a, b in zip(prev_actions, actions):
        if a.keys() != b.keys():
            return False
        for k in a:
            va, vb = a[k], b[k]
            if k in _COORD_KEYS and isinstance(va, (int, float)) and isinstance(vb, (int, float)):
                if abs(float(va) - float(vb)) > tol:
                    return False
            elif va != vb:
                return False
    return True


def execute_skydive_task(
    goal: str,
    key_gemini: str = "",
    max_steps: int = 12,
    stop_event=None,
    status_cb=None,
) -> str:
    """Run Freefall/Skydive's continuous screen-capture + Win32 action loop for `goal` (Groq or Gemini)."""
    clean_goal = (goal or "").strip()
    if not clean_goal:
        return "Tell me what you want Skydive to do on screen."

    gem_key = (key_gemini or "").strip() or get_gemini_key()
    groq_key = get_groq_key()
    if not gem_key and not groq_key:
        return "Skydive needs a Groq or Gemini key in .env to run visual desktop control."

    steps_limit = max(1, min(25, int(max_steps or 12)))
    _clear_esc_latch()
    log_comms("SKYDIVE", f"START goal={clean_goal!r} max_steps={steps_limit} backend={'gemini' if gem_key else 'groq'}")
    _emit_status(status_cb, f"Skydive starting: {clean_goal[:48]}")

    ff_mod = sys.modules.get("freefall_rt")
    if ff_mod is None:
        try:
            import freefall_rt as ff_mod  # type: ignore
        except Exception:
            ff_mod = None

    history: list[str] = []
    recent_clicks: list[dict[str, Any]] = []
    held_mouse_buttons: set[str] = set()
    held_keys: set[str] = set()
    repeat_streak = 0
    last_step_sig = ""
    last_actions: list[dict[str, Any]] | None = None
    last_action_end_t = 0.0

    try:
        for step in range(1, steps_limit + 1):
            if _is_aborted(stop_event):
                log_comms("SKYDIVE", f"ABORTED before step {step}")
                _emit_status(status_cb, "Skydive stopped")
                return "Skydive stopped on your command."

            _emit_status(status_cb, f"Step {step}/{steps_limit}: analyzing screen")
            try:
                if step > 1 and ff_mod is not None and hasattr(ff_mod, "get_fresh_screen_b64"):
                    b64, shot_w, shot_h = ff_mod.get_fresh_screen_b64(
                        max_age_s=0.35, max_width=1280, min_t=last_action_end_t or None
                    )
                else:
                    b64, shot_w, shot_h = tools.capture_screen_b64(max_width=1280)
            except Exception as e:
                log_comms("SKYDIVE", f"CAPTURE_ERR step={step}: {e}")
                return "I couldn't capture the screen for Skydive right now."

            try:
                ui_ctx = tools.summarize_ui_context(limit=25)
            except Exception:
                ui_ctx = ""
            try:
                _, ui_elems = tools.collect_ui_elements(max_items=60)
            except Exception:
                ui_elems = []
            try:
                wins = [w["title"][:45] for w in tools.list_top_windows() if w.get("title") and not w.get("cloaked")][:8]
            except Exception:
                wins = []

            vbounds = get_virtual_screen_bounds()
            exclusions = get_aero_exclusion_rects()

            prompt_parts = [
                f"Goal: {clean_goal}",
                f"Step {step} of {steps_limit}. Screen size: {shot_w}x{shot_h}.",
            ]
            if wins:
                prompt_parts.append("Visible windows: " + " | ".join(wins))
            if ui_ctx:
                prompt_parts.append(ui_ctx)
            if exclusions:
                prompt_parts.append(f"Aero exclusion bounds (do NOT click inside): {exclusions}")
            if history:
                prompt_parts.append("Recent steps:\n" + "\n".join(history[-6:]))
            prompt = "\n".join(prompt_parts)

            actions, summary, err = _request_cu_step(prompt, b64, gem_key, groq_key=groq_key)
            if _is_aborted(stop_event):
                log_comms("SKYDIVE", f"ABORTED after model step {step}")
                _emit_status(status_cb, "Skydive stopped")
                return "Skydive stopped on your command, sir."
            if err and not actions:
                log_comms("SKYDIVE", f"MODEL_ERR step={step}: {err}")
                return "Skydive couldn't reach its vision-action model right now, sir."
            if not actions:
                log_comms("SKYDIVE", f"NO_ACTION step={step}: {summary}")
                return summary or "Skydive finished inspecting the screen, sir."

            step_sig = _quantize_step_sig(actions)
            if step_sig == last_step_sig or _plans_match_within_jitter(last_actions, actions):
                repeat_streak += 1
            else:
                repeat_streak = 0
                last_step_sig = step_sig
                last_actions = actions
            if repeat_streak >= 2:
                log_comms("SKYDIVE", f"STUCK step={step}: repeated identical plan")
                return "Skydive paused because the screen wasn't changing after repeated tries, sir."

            for act in actions:
                if _is_aborted(stop_event):
                    log_comms("SKYDIVE", f"ABORTED during step {step}")
                    _emit_status(status_cb, "Skydive stopped")
                    return "Skydive stopped on your command, sir."

                atype = str(act.get("type") or "").strip().lower()
                if atype == "done":
                    done_msg = str(act.get("summary") or summary or "Completed the visual task, sir.").strip()
                    log_comms("SKYDIVE", f"DONE step={step}: {done_msg}")
                    _emit_status(status_cb, "Skydive complete")
                    return done_msg

                # Resolve coordinates & live UIA context if applicable
                px_pt: tuple[int, int] | None = None
                target_el = None
                if atype in ("click_at", "double_click", "triple_click", "right_click", "middle_click", "move") or (
                    atype in ("type_text", "scroll_at", "mouse_down", "mouse_up") and "x" in act and "y" in act
                ):
                    px_pt = _resolve_xy(act, shot_w, shot_h, vbounds)
                    if px_pt is None and atype not in ("scroll_at", "mouse_down", "mouse_up"):
                        history.append(f"Step {step}: skipped {atype} (missing x/y)")
                        continue
                    if px_pt is None and atype == "scroll_at":
                        px_pt = clamp_to_bounds(vbounds[0] + vbounds[2] // 2, vbounds[1] + vbounds[3] // 2, vbounds)
                    if px_pt is not None:
                        if is_point_in_exclusion(px_pt[0], px_pt[1], exclusions):
                            msg = f"Step {step}: blocked {atype} inside Aero exclusion bounds at {px_pt}"
                            log_comms("SKYDIVE", msg)
                            history.append(msg)
                            continue
                        target_el = _inspect_target_context(px_pt[0], px_pt[1], ui_elems)
                elif atype == "drag_and_drop":
                    s_chk = _resolve_xy(act, shot_w, shot_h, vbounds, "start_x", "start_y") or _resolve_xy(act, shot_w, shot_h, vbounds)
                    e_chk = _resolve_xy(act, shot_w, shot_h, vbounds, "end_x", "end_y") or _resolve_xy(act, shot_w, shot_h, vbounds, "destination_x", "destination_y")
                    target_el = (
                        (s_chk and _inspect_target_context(s_chk[0], s_chk[1], ui_elems))
                        or (e_chk and _inspect_target_context(e_chk[0], e_chk[1], ui_elems))
                        or _inspect_target_context(None, None, ui_elems)
                    )
                elif atype in ("type_text", "key_combination", "key_down"):
                    target_el = _inspect_target_context(None, None, ui_elems)

                # Safety gate
                allowed, safety_msg = check_action_safety(act, target_el, goal=clean_goal)
                if not allowed:
                    log_comms("SKYDIVE", f"SAFETY_STOP step={step} act={atype}: {safety_msg}")
                    _emit_status(status_cb, "Confirmation required")
                    return safety_msg

                # Prune recent_clicks window (2.5s) and enforce retry deduplication (6px threshold)
                now = time.time()
                recent_clicks = [c for c in recent_clicks if now - c["ts"] <= 2.5]
                if px_pt is not None and atype in _SINGLE_CLICK_ACTIONS:
                    if any(is_duplicate_click(atype, px_pt[0], px_pt[1], rc, tolerance_px=6) for rc in recent_clicks):
                        msg = f"Step {step}: skipped duplicate {atype} at {px_pt} (within 6px of recent click)"
                        log_comms("SKYDIVE", msg)
                        history.append(msg)
                        continue

                # Execute action
                _emit_status(status_cb, f"Step {step}/{steps_limit}: {atype}")
                try:
                    if atype == "click_at" and px_pt is not None:
                        _inject_click(px_pt[0], px_pt[1], vbounds, button="left", clicks=1)
                        recent_clicks.append({"type": atype, "px": px_pt[0], "py": px_pt[1], "ts": time.time()})
                        history.append(f"Step {step}: click_at {px_pt}")
                    elif atype == "double_click" and px_pt is not None:
                        _inject_click(px_pt[0], px_pt[1], vbounds, button="left", clicks=2)
                        history.append(f"Step {step}: double_click {px_pt}")
                    elif atype == "triple_click" and px_pt is not None:
                        _inject_click(px_pt[0], px_pt[1], vbounds, button="left", clicks=3)
                        history.append(f"Step {step}: triple_click {px_pt}")
                    elif atype == "right_click" and px_pt is not None:
                        _inject_click(px_pt[0], px_pt[1], vbounds, button="right", clicks=1)
                        recent_clicks.append({"type": atype, "px": px_pt[0], "py": px_pt[1], "ts": time.time()})
                        history.append(f"Step {step}: right_click {px_pt}")
                    elif atype == "middle_click" and px_pt is not None:
                        _inject_click(px_pt[0], px_pt[1], vbounds, button="middle", clicks=1)
                        recent_clicks.append({"type": atype, "px": px_pt[0], "py": px_pt[1], "ts": time.time()})
                        history.append(f"Step {step}: middle_click {px_pt}")
                    elif atype in ("mouse_down", "mouse_up"):
                        btn = str(act.get("button") or "left").strip().lower()
                        if btn not in _BUTTON_DOWN_FLAGS:
                            btn = "left"
                        is_down = atype == "mouse_down"
                        _inject_mouse_button(
                            btn,
                            down=is_down,
                            x=px_pt[0] if px_pt else None,
                            y=px_pt[1] if px_pt else None,
                            bounds=vbounds if px_pt else None,
                        )
                        if is_down:
                            held_mouse_buttons.add(btn)
                        else:
                            held_mouse_buttons.discard(btn)
                        history.append(f"Step {step}: {atype} {btn}")
                    elif atype == "move" and px_pt is not None:
                        _send_mouse_inputs([_move_mouse_input(px_pt[0], px_pt[1], vbounds)])
                        history.append(f"Step {step}: move {px_pt}")
                    elif atype == "drag_and_drop":
                        s_pt = _resolve_xy(act, shot_w, shot_h, vbounds, "start_x", "start_y") or _resolve_xy(act, shot_w, shot_h, vbounds)
                        e_pt = _resolve_xy(act, shot_w, shot_h, vbounds, "end_x", "end_y") or _resolve_xy(act, shot_w, shot_h, vbounds, "destination_x", "destination_y")
                        if s_pt is None or e_pt is None:
                            history.append(f"Step {step}: skipped drag_and_drop (missing start/end)")
                            continue
                        if is_point_in_exclusion(s_pt[0], s_pt[1], exclusions) or is_point_in_exclusion(e_pt[0], e_pt[1], exclusions):
                            history.append(f"Step {step}: blocked drag inside Aero bounds")
                            continue
                        if not _inject_drag(s_pt[0], s_pt[1], e_pt[0], e_pt[1], vbounds, stop_event=stop_event):
                            return "Skydive stopped during drag, sir."
                        history.append(f"Step {step}: drag {s_pt} -> {e_pt}")
                    elif atype == "scroll_at":
                        if px_pt is None:
                            px_pt = clamp_to_bounds(vbounds[0] + vbounds[2] // 2, vbounds[1] + vbounds[3] // 2, vbounds)
                        direction = str(act.get("direction") or "down").lower()
                        raw_mag = act.get("magnitude")
                        try:
                            mag = float(DEFAULT_SCROLL_MAGNITUDE if raw_mag is None else raw_mag)
                        except (TypeError, ValueError):
                            mag = float(DEFAULT_SCROLL_MAGNITUDE)
                        _inject_scroll(px_pt[0], px_pt[1], direction, mag, vbounds)
                        history.append(f"Step {step}: scroll {direction} at {px_pt}")
                    elif atype == "type_text":
                        if px_pt is not None:
                            if any(is_duplicate_click("click_at", px_pt[0], px_pt[1], rc, tolerance_px=6) for rc in recent_clicks):
                                pass  # target field already focused by recent click; continue typing
                            else:
                                _inject_click(px_pt[0], px_pt[1], vbounds, button="left", clicks=1)
                                recent_clicks.append({"type": "click_at", "px": px_pt[0], "py": px_pt[1], "ts": time.time()})
                                time.sleep(0.08)
                        elif hasattr(tools, "ensure_active_editable_focus"):
                            try:
                                tools.ensure_active_editable_focus(timeout_s=0.6)
                            except Exception:
                                pass
                        if act.get("clear_before_typing"):
                            tools.press("ctrl", "a")
                            tools.press("delete")
                        txt = str(act.get("text") or "")
                        if txt:
                            tools.type_text(txt)
                        if act.get("press_enter"):
                            tools.press("enter")
                        history.append(f"Step {step}: type_text ({len(txt)} chars)")
                    elif atype == "key_combination":
                        raw_keys = act.get("keys")
                        parts = [p for p in raw_keys.split("+") if p] if isinstance(raw_keys, str) else [str(p) for p in (raw_keys or [])]
                        mapped = [normalize_key_name(p) for p in parts]
                        if not mapped or any(k is None for k in mapped):
                            history.append(f"Step {step}: unsupported key combo {raw_keys!r}")
                            continue
                        clean_keys = [k for k in mapped if k is not None]
                        _inject_key_combo(clean_keys)
                        if "esc" in clean_keys:
                            _clear_esc_latch()
                        history.append(f"Step {step}: key_combination {'+'.join(clean_keys)}")
                    elif atype in ("key_down", "key_up"):
                        raw_key = str(act.get("key") or act.get("keys") or "").strip()
                        canon_k = normalize_key_name(raw_key)
                        if canon_k is None:
                            history.append(f"Step {step}: unsupported key {raw_key!r}")
                            continue
                        is_up = atype == "key_up"
                        _inject_key_event(canon_k, up=is_up)
                        if is_up:
                            held_keys.discard(canon_k)
                        else:
                            held_keys.add(canon_k)
                        if canon_k == "esc":
                            _clear_esc_latch()
                        history.append(f"Step {step}: {atype} {canon_k}")
                    elif atype == "wait":
                        raw_ms = act.get("ms")
                        raw_sec = act.get("seconds")
                        try:
                            if raw_ms is not None:
                                secs = float(raw_ms) / 1000.0
                            elif raw_sec is not None:
                                secs = float(raw_sec)
                            else:
                                secs = 1.0
                        except (TypeError, ValueError):
                            secs = 1.0
                        secs = max(0.05, min(5.0, secs))
                        end_t = time.time() + secs
                        while time.time() < end_t:
                            if _is_aborted(stop_event):
                                _emit_status(status_cb, "Skydive stopped")
                                return "Skydive stopped on your command, sir."
                            time.sleep(0.05)
                        history.append(f"Step {step}: wait {secs:.1f}s")
                    else:
                        history.append(f"Step {step}: unsupported action {atype}")
                    log_comms("SKYDIVE", history[-1])
                except Exception as e:
                    log_comms("SKYDIVE", f"EXEC_ERR step={step} {atype}: {e}")
                    history.append(f"Step {step}: {atype} failed ({e})")

                if _is_aborted(stop_event):
                    log_comms("SKYDIVE", f"ABORTED after action step {step}")
                    _emit_status(status_cb, "Skydive stopped")
                    return "Skydive stopped on your command."

                if ff_mod is not None and hasattr(ff_mod, "trigger_screen_burst"):
                    ff_mod.trigger_screen_burst(1.2)
                # Short settle delay for UI to repaint between steps
                time.sleep(0.14)
                last_action_end_t = time.monotonic()
    finally:
        for btn in list(held_mouse_buttons):
            try:
                _inject_mouse_button(btn, down=False)
            except Exception:
                pass
        for k in list(held_keys):
            try:
                _inject_key_event(k, up=True)
            except Exception:
                pass

    log_comms("SKYDIVE", f"MAX_STEPS reached ({steps_limit})")
    return f"Skydive completed {steps_limit} visual steps on '{clean_goal[:40]}', sir."
