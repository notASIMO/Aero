"""Aero tools: OS + browser automation driven by the live Windows UI Automation tree.

Rules this module follows
- No hardcoded screen ratios/coordinates anywhere. Elements are found by role/name in
  the live accessibility tree of Brave (Chromium exposes the DOM through UIA) and are
  activated with UIA patterns (Invoke / DoDefaultAction). Only if a pattern is missing do
  we click the element's *live* UIA bounding rectangle.
- Existing tabs are never navigated unless the tab is verified (by its real URL in the
  omnibox) to be on the target site. Otherwise a NEW tab is opened.
- Results are verified (page title / URL) and reported honestly.

Run `python tools.py --diag spotify|youtube` on Windows to dump what the UIA layer sees.
"""
import os
import re
import io
import sys
import math
import time
import json
import shlex
import shutil
import base64
import ctypes
import difflib
import tempfile
import contextlib
import threading
import subprocess
import urllib.parse
import webbrowser
from ctypes import wintypes

IS_WIN = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COMMS_LOG_FILE = os.path.join(BASE_DIR, "aero_comms_history.log")
POWERSHELL_EXE = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
AGY_EXE = os.path.join(os.path.expanduser("~"), ".gemini", "bin", "agy.exe")
_trace_lock = threading.Lock()


def _log_comms_line(tag: str, detail: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{tag}]: {detail}\n"
    try:
        with _trace_lock:
            with open(COMMS_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _tab_trace(event: str, detail: str = "") -> None:
    """Append structured browser/tab telemetry to aero_comms_history.log."""
    _log_comms_line("TAB_TRACE", f"{event} | {detail}")

if IS_WIN:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

try:
    import uiautomation as auto
    from uiautomation import uiautomation as _uia
    try:
        from comtypes.gen import UIAutomationClient as _uac
        _TREE_SCOPE_DESCENDANTS = getattr(_uac, "TreeScope_Descendants", 4)
    except Exception:
        _TREE_SCOPE_DESCENDANTS = 4
    HAS_UIA = IS_WIN
except Exception:  # not installed / not Windows
    auto = None
    _uia = None
    _TREE_SCOPE_DESCENDANTS = 4
    HAS_UIA = False


def com_thread_scope():
    """Initialize COM/UIA on background worker threads cleanly."""
    if HAS_UIA and _uia is not None and hasattr(_uia, "UIAutomationInitializerInThread"):
        return _uia.UIAutomationInitializerInThread()
    return contextlib.nullcontext()


def _uia_ctrl_from_handle(hwnd: int):
    if not HAS_UIA or not hwnd:
        return None
    try:
        return auto.ControlFromHandle(hwnd)
    except Exception:
        return None

user32 = ctypes.windll.user32 if IS_WIN else None


# ----------------------------------------------------------------------------
# Pure selection logic (unit-tested; no OS access)
# ----------------------------------------------------------------------------
_ORD_WORDS = {
    "first": 0, "1st": 0, "1": 0, "one": 0, "top": 0,
    "second": 1, "2nd": 1, "2": 1, "two": 1,
    "third": 2, "3rd": 2, "3": 2, "three": 2,
    "fourth": 3, "4th": 3, "4": 3, "four": 3,
    "fifth": 4, "5th": 4, "5": 4, "five": 4,
    "sixth": 5, "6th": 5, "6": 5, "six": 5,
    "seventh": 6, "7th": 6, "7": 6, "seven": 6,
    "eighth": 7, "8th": 7, "8": 7, "eight": 7,
    "ninth": 8, "9th": 8, "9": 8, "nine": 8,
    "tenth": 9, "10th": 9, "10": 9, "ten": 9,
}
_LAST_WORDS = {"last", "final", "bottom", "end"}
_NUM_ORD_RE = re.compile(r"^(\d+)(?:st|nd|rd|th)?$")


def resolve_ordinal(ordinal, total: int) -> int:
    """Map 'first'/'second'/'last'/... to a list index. Empty or unknown -> first."""
    if total <= 0:
        return 0
    raw = str(ordinal or "").lower().strip()
    if not raw:
        return 0
    if "second to last" in raw or "penultimate" in raw:
        return max(0, total - 2)
    words = re.findall(r"[a-z0-9]+", raw)
    if any(w in _LAST_WORDS for w in words):
        return total - 1
    for w in words:
        if w in _ORD_WORDS:
            return min(_ORD_WORDS[w], total - 1)
        m = _NUM_ORD_RE.match(w)
        if m:
            n = int(m.group(1))
            if n >= 1:
                return min(n - 1, total - 1)
    return 0


def _tokens(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def title_score(query: str, name: str) -> float:
    """0..1 similarity of a spoken title to a UI label (tolerates ASR typos)."""
    q, n = _tokens(query), _tokens(name)
    if not q or not n:
        return 0.0
    hit = 0.0
    for qt in q:
        if qt in n:
            hit += 1.0
        else:
            best = max((difflib.SequenceMatcher(None, qt, nt).ratio() for nt in n), default=0.0)
            hit += best if best >= (0.7 if len(qt) >= 5 else 0.85) else 0.0
    score = hit / len(q)
    if " ".join(q) in " ".join(n):
        score = min(1.0, score + 0.15)
    return score


def pick_candidate(cands: list[dict], ordinal: str = "", title: str = ""):
    """Choose by title if given, else by ordinal (default first). cands: [{'name':..}, ..]"""
    if not cands:
        return None
    if title.strip():
        scored = [(title_score(title, c["name"]), i) for i, c in enumerate(cands)]
        best = max(scored, key=lambda t: (t[0], -t[1]))
        return cands[best[1]] if best[0] >= 0.5 else None
    return cands[resolve_ordinal(ordinal, len(cands))]


def extract_video_id(href: str) -> str:
    m = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", href or "")
    return m.group(1) if m else ""


def spotify_play_label(name: str) -> str:
    """'Play Sapphire by Ed Sheeran' -> 'Sapphire'."""
    t = re.sub(r"^\s*play\s+", "", name or "", flags=re.I)
    return re.split(r"\s+by\s+", t, maxsplit=1, flags=re.I)[0].strip()


# ----------------------------------------------------------------------------
# Win32 helpers (keys, windows, focus)
# ----------------------------------------------------------------------------
VK = {
    "ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "tab": 0x09, "enter": 0x0D,
    "esc": 0x1B, "escape": 0x1B, "space": 0x20, "back": 0x08, "backspace": 0x08,
    "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D, "printscreen": 0x2C, "capslock": 0x14,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "pgup": 0x21, "pgdn": 0x22, "home": 0x24, "end": 0x23,
    "=": 0xBB, "plus": 0xBB, "-": 0xBD, "minus": 0xBD, "/": 0xBF, ",": 0xBC, ".": 0xBE,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    "playpause": 0xB3, "next": 0xB0, "prev": 0xB1, "volup": 0xAF, "voldown": 0xAE, "mute": 0xAD,
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
    **{chr(c): c for c in range(ord("0"), ord("9") + 1)},
}
_EXTENDED_VKS = {
    "win", "left", "up", "right", "down", "pgup", "pgdn", "home", "end",
    "insert", "ins", "delete", "del", "printscreen",
    "playpause", "next", "prev", "volup", "voldown", "mute",
}


OUR_TAG = 0x05C7D1FE
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
_INPUT_KEYBOARD = 1


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


def press(*names: str):
    """Press a key chord using hardware-level SendInput events tagged with OUR_TAG."""
    if not IS_WIN:
        return
    items = [(VK[n], _KEYEVENTF_EXTENDEDKEY if n in _EXTENDED_VKS else 0) for n in names if n in VK]
    if not items:
        return
    events = []
    for c, ext in items:
        events.append(_INPUT(type=_INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(c, 0, ext, 0, OUR_TAG))))
    for c, ext in reversed(items):
        events.append(_INPUT(type=_INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(c, 0, ext | _KEYEVENTF_KEYUP, 0, OUR_TAG))))
    arr = (_INPUT * len(events))(*events)
    user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))
    time.sleep(0.03)


def is_hwnd_cloaked(h: int) -> bool:
    try:
        val = wintypes.DWORD()
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(h, 14, ctypes.byref(val), ctypes.sizeof(val))
        return res == 0 and bool(val.value)
    except Exception:
        return False


def list_top_windows() -> list[dict]:
    """All visible top-level windows (any virtual desktop) in z-order."""
    out: list[dict] = []
    if not IS_WIN:
        return out
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _):
        if user32.IsWindowVisible(h):
            n = user32.GetWindowTextLengthW(h)
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(h, buf, n + 1)
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(h, cls, 256)
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            out.append({"hwnd": h, "title": buf.value, "cls": cls.value, "pid": pid.value, "cloaked": is_hwnd_cloaked(h)})
        return True

    user32.EnumWindows(proc(cb), 0)
    return out


def find_windows_by_title(keyword: str) -> list[dict]:
    kw = keyword.lower().strip()
    matches = [w for w in list_top_windows()
               if w["title"] and kw in w["title"].lower() and "aeroos" not in w["title"].lower()]
    # Prioritize active desktop (uncloaked) windows first
    return sorted(matches, key=lambda w: 1 if w.get("cloaked") else 0)


def focus_hwnd(hwnd: int) -> bool:
    if not IS_WIN or not hwnd:
        return False
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        if user32.GetForegroundWindow() == hwnd:
            return True
        fg = user32.GetForegroundWindow()
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None)
        attached = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            if user32.GetForegroundWindow() != hwnd:
                # Fallback Alt tap lifts stubborn foreground locks without activating menu bars unnecessarily
                user32.keybd_event(0x12, 0, 0, 0)
                user32.keybd_event(0x12, 0, 2, 0)
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        time.sleep(0.12)
        return user32.GetForegroundWindow() == hwnd
    except Exception:
        return False


def get_brave_path() -> str:
    for p in (r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
              r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
              os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe")):
        if os.path.exists(p):
            return p
    return "brave"


def normalize_url(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return "https://www.google.com"
    if s.startswith(("http://", "https://")):
        return s
    return "https://" + s.lstrip("/")


_tab_launch_lock = threading.Lock()
_last_tab_launch: dict = {"url": "", "ts": 0.0, "ok": True}


def _tab_dedup_key(url: str) -> str:
    s = normalize_url(url).strip()
    try:
        p = urllib.parse.urlparse(s)
        host = p.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        path = (p.path or "/").rstrip("/") or "/"
        q = f"?{p.query}" if p.query else ""
        return f"{host}{path}{q}"
    except Exception:
        return s.rstrip("/").lower()


def launch_brave_new_tab(url: str, dedup: bool = True):
    """With Brave running this opens a NEW tab in the last active window (never reuses a tab)."""
    target_url = normalize_url(url) if (url or "").strip() else "https://www.google.com"
    dedup_key = _tab_dedup_key(target_url)
    brave = get_brave_path()
    with _tab_launch_lock:
        now = time.time()
        if dedup and _last_tab_launch["url"] == dedup_key and (now - _last_tab_launch["ts"]) < 2.5:
            _tab_trace("SKIP_DUP_TAB", f"url={target_url} dt={now - _last_tab_launch['ts']:.2f}s")
            return True
        try:
            subprocess.Popen([brave, target_url], creationflags=CREATE_NO_WINDOW)
            _last_tab_launch.update({"url": dedup_key, "ts": time.time(), "ok": True})
            _tab_trace("LAUNCH_TAB", f"brave={brave} url={target_url}")
            return True
        except Exception as e:
            _tab_trace("LAUNCH_TAB_ERR", f"brave={brave} url={target_url} err={e}")
            try:
                opened = webbrowser.open(target_url)
                _last_tab_launch.update({"url": dedup_key, "ts": time.time(), "ok": bool(opened)})
                _tab_trace("LAUNCH_TAB_FALLBACK", f"webbrowser url={target_url} ok={opened}")
                return bool(opened)
            except Exception as e2:
                _last_tab_launch["ok"] = False
                _tab_trace("LAUNCH_TAB_FAIL", f"url={target_url} err={e2}")
                return False


def wait_for(fn, timeout: float, interval: float = 0.2):
    end = time.time() + timeout
    while True:
        try:
            v = fn()
        except Exception:
            v = None
        if v:
            return v
        if time.time() >= end:
            return None
        time.sleep(interval)


# ----------------------------------------------------------------------------
# UIA helpers
# ----------------------------------------------------------------------------
def _ct(name: str):
    return getattr(auto.ControlType, name)


def uia_find(
    root,
    *,
    control_type: str = "",
    control_types: tuple[str, ...] | list[str] = (),
    class_name: str = "",
    first: bool = False,
):
    """Native UIA FindAll/FindFirst (fast). Falls back to a bounded tree walk."""
    if not HAS_UIA or root is None or _uia is None:
        return None if first else []
    types_wanted = tuple(control_types) if control_types else ((control_type,) if control_type else ())
    try:
        iua = _uia._AutomationClient.instance().IUIAutomation
        conds = []
        if len(types_wanted) == 1:
            conds.append(iua.CreatePropertyCondition(auto.PropertyId.ControlTypeProperty, int(_ct(types_wanted[0]))))
        elif len(types_wanted) > 1:
            or_conds = [
                iua.CreatePropertyCondition(auto.PropertyId.ControlTypeProperty, int(_ct(ct)))
                for ct in types_wanted
            ]
            conds.append(iua.CreateOrConditionFromArray(or_conds))
        if class_name:
            conds.append(iua.CreatePropertyCondition(auto.PropertyId.ClassNameProperty, class_name))
        if not conds:
            cond = iua.CreateTrueCondition()
        elif len(conds) == 1:
            cond = conds[0]
        else:
            cond = iua.CreateAndConditionFromArray(conds)
        mk = auto.Control.CreateControlFromElement
        if first:
            el = root.Element.FindFirst(_TREE_SCOPE_DESCENDANTS, cond)
            return mk(el) if el else None
        arr = root.Element.FindAll(_TREE_SCOPE_DESCENDANTS, cond)
        return [mk(arr.GetElement(i)) for i in range(arr.Length)]
    except Exception:
        pass
    # Fallback: bounded walk
    found = []
    wanted_set = set(types_wanted)
    try:
        for ctrl, _ in auto.WalkControl(root, includeTop=False, maxDepth=24):
            if wanted_set and ctrl.ControlTypeName not in wanted_set:
                continue
            if class_name and ctrl.ClassName != class_name:
                continue
            if first:
                return ctrl
            found.append(ctrl)
            if len(found) > 800:
                break
    except Exception:
        pass
    return None if first else found


def uia_activate(ctrl) -> str:
    """Activate an element via UIA patterns; click its live rectangle only as a last resort."""
    for getter, call in (("GetInvokePattern", "Invoke"),
                         ("GetLegacyIAccessiblePattern", "DoDefaultAction")):
        try:
            pat = getattr(ctrl, getter)()
            if pat:
                getattr(pat, call)()
                return call
        except Exception:
            continue
    try:
        sp = ctrl.GetScrollItemPattern()
        if sp:
            sp.ScrollIntoView()
    except Exception:
        pass
    try:
        ctrl.Click(simulateMove=False)  # live UIA rect of this element, not a screen ratio
        return "Click"
    except Exception:
        return ""


def ctrl_name(c) -> str:
    try:
        return (c.Name or "").strip()
    except Exception:
        return ""


def ctrl_offscreen(c) -> bool:
    try:
        return bool(c.IsOffscreen)
    except Exception:
        return False


def ctrl_href(c) -> str:
    try:
        return (c.GetLegacyIAccessiblePattern().Value or "")
    except Exception:
        return ""


def prefer_visible(items: list[dict]) -> list[dict]:
    vis = [i for i in items if not i.get("offscreen")]
    return vis or items


# ----------------------------------------------------------------------------
# Brave: windows, tabs, URLs
# ----------------------------------------------------------------------------
def _hwnd_rect(hwnd: int) -> list[int] | None:
    if not IS_WIN or not hwnd:
        return None
    try:
        rc = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            if rc.right > rc.left and rc.bottom > rc.top:
                return [int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)]
    except Exception:
        pass
    return None


_K32_PROC = None
if IS_WIN:
    try:
        _K32_PROC = ctypes.WinDLL("kernel32", use_last_error=True)
        _K32_PROC.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _K32_PROC.OpenProcess.restype = wintypes.HANDLE
        _K32_PROC.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
        ]
        _K32_PROC.QueryFullProcessImageNameW.restype = wintypes.BOOL
        _K32_PROC.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        _K32_PROC.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        _K32_PROC.CloseHandle.argtypes = [wintypes.HANDLE]
        _K32_PROC.CloseHandle.restype = wintypes.BOOL
    except Exception:
        _K32_PROC = None


def _pid_name(pid: int) -> str:
    """Fast Win32 lookup for process basename (never blocks like psutil.process_iter)."""
    if not IS_WIN or not pid:
        return ""
    try:
        k32 = _K32_PROC
        if k32 is not None:
            h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if h:
                try:
                    buf = ctypes.create_unicode_buffer(520)
                    sz = wintypes.DWORD(520)
                    if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                        return os.path.basename(buf.value).lower()
                finally:
                    k32.CloseHandle(h)
    except Exception:
        pass
    try:
        import psutil
        return psutil.Process(pid).name().lower()
    except Exception:
        return ""


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _has_running_process(needle: str) -> bool:
    """Fast Win32 snapshot check for a running process matching needle (exact exe name/stem)."""
    if not IS_WIN or not needle:
        return False
    target = needle.strip().lower()
    target_exe = target if target.endswith(".exe") else f"{target}.exe"
    try:
        k32 = _K32_PROC
        if k32 is None:
            return False
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if not snap or snap == ctypes.c_void_p(-1).value:
            return False
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                exe = (entry.szExeFile or "").strip().lower()
                if exe == target or exe == target_exe:
                    return True
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
            return False
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return False


def brave_windows() -> list:
    """UIA controls for real Brave browser windows."""
    wins = []
    titles = []
    if not HAS_UIA:
        _tab_trace("BRAVE_WINDOWS", "UIA unavailable")
        return wins

    candidates = []
    has_brave_win = False
    has_chrome_win = False
    for w in list_top_windows():
        if w["cls"] != "Chrome_WidgetWin_1":
            continue
        title = (w.get("title") or "").strip()
        if not title or "aeroos" in title.lower():
            continue
        tlow = title.lower()
        if tlow.startswith("devtools"):
            continue
        iconic = bool(IS_WIN and user32.IsIconic(w["hwnd"]))
        if not iconic:
            rect = _hwnd_rect(w["hwnd"])
            if not rect or (rect[2] - rect[0]) < 120 or (rect[3] - rect[1]) < 80:
                continue
        pname = _pid_name(w["pid"])
        if pname in ("brave.exe", "brave"):
            has_brave_win = True
            candidates.append((w, title, pname, iconic))
        elif "chrome" in pname:
            has_chrome_win = True
            candidates.append((w, title, pname, iconic))
        elif not pname and (tlow == "brave" or tlow.endswith("- brave")):
            candidates.append((w, title, pname, iconic))

    skip_chrome = False
    if has_chrome_win:
        skip_chrome = has_brave_win or _has_running_process("brave")

    # Prefer active-desktop unminimized windows first
    candidates.sort(key=lambda item: (1 if item[0].get("cloaked") else 0, 1 if item[3] else 0))

    for w, title, pname, _iconic in candidates:
        if skip_chrome and "chrome" in pname and "brave" not in pname:
            continue
        try:
            c = _uia_ctrl_from_handle(w["hwnd"])
            if c is None:
                continue
            if pname in ("brave.exe", "brave") or ("chrome" in pname and not skip_chrome):
                # Real browser process + Chrome_WidgetWin_1 + valid geometry/title:
                # do NOT drop during tab navigation when UIA omnibox/DocumentControl hasn't hydrated yet.
                wins.append(c)
                titles.append(title[:50])
            else:
                has_ob = omnibox(c) is not None
                has_doc = True if has_ob else (page_document(c) is not None)
                if has_ob or has_doc or bool(tab_items(c)):
                    wins.append(c)
                    titles.append(title[:50])
        except Exception:
            continue
    _tab_trace("BRAVE_WINDOWS", f"count={len(wins)} titles={titles}")
    return wins


def omnibox(win):
    win_rect = ctrl_rect(win)
    win_top = win_rect[1] if win_rect else None
    dpi_scale = 1.0
    if IS_WIN:
        try:
            hwnd = getattr(win, "NativeWindowHandle", 0) or 0
            u = ctypes.windll.user32
            if hwnd and hasattr(u, "GetDpiForWindow"):
                dpi = u.GetDpiForWindow(hwnd)
                if dpi:
                    dpi_scale = max(1.0, min(3.0, dpi / 96.0))
        except Exception:
            pass
    chrome_band = int(round(160 * dpi_scale))
    ob = uia_find(win, control_type="EditControl", class_name="OmniboxViewViews", first=True)
    if ob is not None:
        return ob
    doc = page_document(win)
    doc_rect = ctrl_rect(doc) if doc is not None else None
    doc_top = doc_rect[1] if doc_rect else None
    for e in uia_find(win, control_type="EditControl"):
        try:
            cls = (getattr(e, "ClassName", "") or "").strip()
        except Exception:
            cls = ""
        nm = ctrl_name(e).lower()
        if any(bad in nm for bad in ("tab search", "find in page", "search tabs", "filter")):
            continue
        if cls == "OmniboxViewViews" or "omnibox" in cls.lower():
            return e
        if any(k in nm for k in ("address and search", "address bar", "web address", "enter address", "location bar", "omnibox")):
            return e
        try:
            aid = (getattr(e, "AutomationId", "") or "").strip()
        except Exception:
            aid = ""
        rect = ctrl_rect(e)
        above_doc = (doc_top is None) or (rect is not None and rect[1] < doc_top)
        in_top_chrome = (win_top is None) or (rect is not None and rect[1] <= win_top + chrome_band)
        if not above_doc or not in_top_chrome:
            continue
        is_view_id = bool(re.match(r"^view_\d+$", aid)) or ("omnibox" in aid.lower()) or ("location" in cls.lower())
        if is_view_id:
            val = ""
            try:
                val = (e.GetValuePattern().Value or "").strip().lower()
            except Exception:
                val = ""
            if any(k in nm for k in ("address", "url", "location")) or val.startswith(("http://", "https://", "brave://", "chrome://")):
                return e
        if "address" in nm or "url" in nm:
            return e
    return None


def omnibox_url(win) -> str:
    ob = omnibox(win)
    if ob is None:
        return ""
    try:
        val = (ob.GetValuePattern().Value or "").strip()
        if val:
            return val
    except Exception:
        pass
    try:
        return (ob.Name or "").strip()
    except Exception:
        return ""


def page_document(win):
    return uia_find(win, control_type="DocumentControl", first=True)


def tab_items(win) -> list:
    return uia_find(win, control_type="TabItemControl")


def tab_selected(tab) -> bool:
    try:
        return bool(tab.GetSelectionItemPattern().IsSelected)
    except Exception:
        return False


def select_tab(tab) -> bool:
    try:
        tab.GetSelectionItemPattern().Select()
        return True
    except Exception:
        return uia_activate(tab) != ""


SITES = {
    "spotify": {"host": "spotify.com", "hints": ("spotify", "web player"),
                "home": "https://open.spotify.com"},
    "youtube": {"host": "youtube.com", "hints": ("youtube",),
                "home": "https://www.youtube.com"},
    "google":  {"host": "google.com", "hints": ("google",),
                "home": "https://www.google.com"},
    "gemini":  {"host": "gemini.google.com", "hints": ("gemini", "google gemini"),
                "home": "https://gemini.google.com/app"},
}


def _url_matches_host(raw_url: str, host: str) -> bool:
    u = (raw_url or "").strip()
    if not u:
        return False
    try:
        hn = (urllib.parse.urlparse(normalize_url(u)).hostname or "").lower().rstrip(".")
    except Exception:
        return False
    target = host.lower().rstrip(".")
    return hn == target or hn.endswith("." + target)


def _window_matches_site(w, host: str, hints: tuple[str, ...]) -> tuple[bool, str, str]:
    u = omnibox_url(w).lower()
    t = _page_title(w).lower()
    wt = ctrl_name(w).lower()
    if u:
        return _url_matches_host(u, host), u, (t or wt)
    other_hosts = [cfg["host"] for cfg in SITES.values() if cfg["host"] != host]
    other_hints = [h for cfg in SITES.values() if cfg["host"] != host for h in cfg.get("hints", ())]
    if any(oh in wt or oh in t for oh in other_hosts):
        return False, u, (t or wt)
    if any(wt == oh or wt.endswith(f"{oh} - brave") for oh in other_hints):
        return False, u, (t or wt)
    matched = (
        host in t
        or host in wt
        or any(wt == h or wt.endswith(f"{h} - brave") or f"- {h}" in wt or h in t for h in hints)
    )
    return matched, u, (t or wt)


def locate_site_window(site: str):
    """Find a Brave window whose ACTIVE tab is on the site, or select a verified site tab.

    A tab is only ever treated as the site's tab after its omnibox URL confirms it, so a
    work tab titled e.g. 'Spotify API docs' is never hijacked. Tabs we select while
    probing are restored if they turn out not to match.
    """
    cfg = SITES.get(site, {})
    if not cfg:
        return None
    host = cfg["host"]
    hints = cfg.get("hints", ())
    wins = brave_windows()
    _tab_trace("LOCATE_SITE_START", f"site={site} wins={len(wins)}")
    for w in wins:
        matched, u, t = _window_matches_site(w, host, hints)
        if matched:
            _tab_trace("LOCATE_SITE_ACTIVE_HIT", f"site={site} url={u!r} title={t[:48]!r}")
            return w
    for w in wins:
        tabs = tab_items(w)
        tab_names = [ctrl_name(tb)[:36] for tb in tabs[:12]]
        _tab_trace("LOCATE_SITE_PROBE_TABS", f"site={site} tab_count={len(tabs)} tabs={tab_names}")
        original = next((t for t in tabs if tab_selected(t)), None)
        for t in tabs:
            nm = ctrl_name(t).lower()
            if not any(h in nm for h in hints) or tab_selected(t):
                continue
            if select_tab(t):
                matched = wait_for(lambda: _window_matches_site(w, host, hints)[0], 1.2, 0.1)
                _tab_trace("LOCATE_SITE_PROBE_TAB", f"site={site} tab={nm[:40]!r} matched={bool(matched)} url={omnibox_url(w)!r}")
                if matched:
                    return w
        if original is not None:
            restored = select_tab(original)
            _tab_trace("LOCATE_SITE_RESTORE_TAB", f"site={site} orig={ctrl_name(original)[:36]!r} ok={restored}")
    _tab_trace("LOCATE_SITE_MISS", f"site={site}")
    return None


def _site_for_url(url: str) -> tuple[str, dict]:
    for s_name, cfg in SITES.items():
        if _url_matches_host(url, cfg["host"]):
            return s_name, cfg
    try:
        hn = (urllib.parse.urlparse(normalize_url(url)).hostname or "").lower().lstrip(".")
    except Exception:
        hn = ""
    return "", {"host": hn, "hints": (hn.split(".")[0],) if hn else ()}


def navigate_verified_tab(win, url: str, site: str = "") -> bool:
    target_url = normalize_url(url)
    s_name, cfg = ((site, SITES[site]) if site in SITES else _site_for_url(target_url))
    host = cfg.get("host", "")
    hints = cfg.get("hints", ())

    # Verify win's active tab actually belongs to this target site before navigating
    live_url = omnibox_url(win)
    if live_url:
        if host and not _url_matches_host(live_url, host):
            _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=False reason=host_mismatch live={live_url!r}")
            return False
    else:
        matched, _u, title_seen = _window_matches_site(win, host, hints) if host else (False, "", "")
        if not matched:
            _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=False reason=unverified_tab title={title_seen[:48]!r}")
            return False

    hwnd = 0
    try:
        hwnd = int(getattr(win, "NativeWindowHandle", 0) or 0)
    except Exception:
        hwnd = 0

    ob = omnibox(win)
    if ob is not None:
        try:
            if hwnd:
                focus_hwnd(hwnd)
            try:
                ob.SetFocus()
            except Exception:
                pass
            ob.GetValuePattern().SetValue(target_url)
            ob.SendKeys("{Enter}", waitTime=0.05)
            _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=True method=omnibox site={s_name or host}")
            return True
        except Exception as e:
            _tab_trace("NAVIGATE_TAB_UIA_ERR", f"url={target_url} err={e}")

    # Fallback when omnibox control is unavailable/unresponsive: safely focus verified window and use Ctrl+L
    if not hwnd or not focus_hwnd(hwnd):
        _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=False reason=no_omnibox_focus_failed")
        return False
    if IS_WIN and user32.GetForegroundWindow() != hwnd:
        _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=False reason=no_omnibox_not_foreground")
        return False

    try:
        time.sleep(0.08)
        if IS_WIN and user32.GetForegroundWindow() != hwnd:
            _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=False reason=lost_foreground_before_ctrl_l")
            return False
        press("ctrl", "l")
        time.sleep(0.09)
        ob_after = omnibox(win)
        if ob_after is not None:
            try:
                cur_val = (ob_after.GetValuePattern().Value or "").strip()
            except Exception:
                cur_val = ""
            if cur_val and host and not _url_matches_host(cur_val, host):
                _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=False reason=ctrl_l_host_mismatch live={cur_val!r}")
                return False
            try:
                ob_after.GetValuePattern().SetValue(target_url)
                ob_after.SendKeys("{Enter}", waitTime=0.05)
                _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=True method=ctrl_l_omnibox")
                return True
            except Exception:
                pass
        if IS_WIN and user32.GetForegroundWindow() != hwnd:
            _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=False reason=lost_foreground_before_paste")
            return False
        if set_clipboard_text(target_url):
            press("ctrl", "v")
        elif not type_text(target_url):
            _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=False reason=ctrl_l_input_failed")
            return False
        time.sleep(0.08)
        press("enter")
        time.sleep(0.35)
        post_url = omnibox_url(win)
        if post_url and host and not _url_matches_host(post_url, host):
            _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=False reason=post_url_mismatch post={post_url!r}")
            return False
        _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=True method=ctrl_l")
        return True
    except Exception as e:
        _tab_trace("NAVIGATE_TAB", f"url={target_url} ok=False err={e}")
        return False


def _match_site_or_tab(cfg: dict, site: str):
    host = cfg["host"]
    hints = cfg.get("hints", ())
    wins = brave_windows()
    for w in wins:
        if _window_matches_site(w, host, hints)[0]:
            return w
    return None


def prepare_site(site: str, url: str, navigate: bool):
    """Return (brave_win_control, how) with the site's tab active. Never touches work tabs."""
    cfg = SITES[site]
    win = locate_site_window(site)
    if win is not None:
        try:
            focus_hwnd(win.NativeWindowHandle)
        except Exception:
            pass
        if navigate and url:
            nav_ok = navigate_verified_tab(win, url, site=site)
            if not nav_ok:
                _tab_trace("PREPARE_SITE_NAV_FALLBACK", f"site={site} url={url}")
            else:
                _tab_trace("PREPARE_SITE", f"site={site} how=existing navigate={navigate} url={url}")
                return win, "existing"
        else:
            _tab_trace("PREPARE_SITE", f"site={site} how=existing navigate={navigate} url={url}")
            return win, "existing"

    target_url = url or cfg["home"]
    try:
        launch_res = launch_brave_new_tab(target_url)
        launch_ok = (launch_res is not False)
    except Exception as e:
        _tab_trace("PREPARE_SITE_LAUNCH_EXC", f"site={site} url={target_url} err={e}")
        return None, "failed"
    if not launch_ok:
        _tab_trace("PREPARE_SITE_LAUNCH_FAIL", f"site={site} url={target_url}")
        return None, "failed"

    win = wait_for(lambda: _match_site_or_tab(cfg, site), 6.5, 0.25)
    if win is None:
        win = locate_site_window(site)
    if win is None:
        win = wait_for(lambda: locate_site_window(site), 1.5, 0.35)
    if win is not None:
        try:
            focus_hwnd(win.NativeWindowHandle)
        except Exception:
            pass
    _tab_trace("PREPARE_SITE", f"site={site} how=new url={target_url} win_found={win is not None}")
    return win, "new"


# ----------------------------------------------------------------------------
# Spotify
# ----------------------------------------------------------------------------
def spotify_candidates(win) -> list[dict]:
    doc = page_document(win) or win
    out = []
    for b in uia_find(doc, control_type="ButtonControl"):
        nm = ctrl_name(b)
        low = nm.lower()
        if not low.startswith("play ") or len(nm) < 7:
            continue          # the player-bar button is named exactly "Play"/"Pause"
        out.append({"name": nm, "ctrl": b, "offscreen": ctrl_offscreen(b)})
    return prefer_visible(out)


def _page_title(win) -> str:
    d = page_document(win)
    return ctrl_name(d) if d is not None else ""


def _window_matches_search_query(win, query: str, site: str) -> bool:
    """Return True when win already shows search results matching all normalized query tokens on that site's host."""
    q_toks = _tokens(query)
    if not q_toks or win is None:
        return False
    cfg = SITES.get(site, {})
    host = cfg.get("host", "")
    live_url = omnibox_url(win).lower()
    if live_url and host and not _url_matches_host(live_url, host):
        return False
    if site == "spotify":
        if "/search/" in live_url:
            u_toks = _tokens(urllib.parse.unquote_plus(live_url))
            if all(qt in u_toks for qt in q_toks):
                return True
        if live_url:
            return False
        title_txt = f"{_page_title(win)} {ctrl_name(win)}".lower()
        t_toks = _tokens(title_txt)
        return ("search" in title_txt and "spotify" in title_txt and all(qt in t_toks for qt in q_toks))
    if site == "youtube":
        if "search_query=" in live_url:
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(normalize_url(live_url)).query)
                sq = " ".join(qs.get("search_query", []))
            except Exception:
                sq = urllib.parse.unquote_plus(live_url)
            u_toks = _tokens(sq or urllib.parse.unquote_plus(live_url))
            if all(qt in u_toks for qt in q_toks):
                return True
        if live_url:
            return False
        title_txt = f"{_page_title(win)} {ctrl_name(win)}".lower()
        t_toks = _tokens(title_txt)
        return ("youtube" in title_txt and all(qt in t_toks for qt in q_toks))
    return False


def execute_spotify_tool(action: str, song_query: str = "", ordinal: str = "", title: str = "") -> str:
    act = (action or "").lower().strip()
    _tab_trace("SPOTIFY_CMD", f"action={act} query={song_query!r} ordinal={ordinal!r} title={title!r}")
    if act in ("pause", "resume", "toggle"):
        press("playpause")
        return "Toggled playback, sir."
    if act == "next":
        press("next")
        return "Next track, sir."
    if act == "previous":
        press("prev")
        return "Previous track, sir."

    if act == "open" and not song_query:
        win, how = prepare_site("spotify", SITES["spotify"]["home"], navigate=False)
        if win is not None:
            _tab_trace("SPOTIFY_OPEN_OK", f"how={how}")
            return "Spotify is open, sir."
        if how == "new":
            _tab_trace("SPOTIFY_OPEN_NEW_TAB", "waiting_for_dom")
            return "Opened Spotify in browser, sir."
        try:
            os.startfile("spotify:")
            _tab_trace("SPOTIFY_FALLBACK_DESKTOP", "uri=spotify:")
            return "Opened Spotify desktop, sir."
        except Exception:
            webbrowser.open(SITES["spotify"]["home"])
            _tab_trace("SPOTIFY_FALLBACK_WEBBROWSER", f"url={SITES['spotify']['home']}")
            return "Opened Spotify in browser, sir."

    searching = bool(song_query) and act != "play_visible_option"
    url = f"https://open.spotify.com/search/{urllib.parse.quote(song_query.strip())}/tracks" if searching else ""
    already_on_search = False
    win = None
    how = ""
    if searching and act == "search_and_play":
        existing = locate_site_window("spotify")
        if existing is not None and _window_matches_search_query(existing, song_query, "spotify"):
            win, how = existing, "existing"
            already_on_search = True
            try:
                focus_hwnd(win.NativeWindowHandle)
            except Exception:
                pass
            _tab_trace("SPOTIFY_REUSE_SEARCH", f"query={song_query!r} title={(_page_title(win) or ctrl_name(win))[:48]!r}")

    if win is None:
        win, how = prepare_site("spotify", url or SITES["spotify"]["home"], navigate=searching)
    if win is None:
        if how == "new":
            _tab_trace("SPOTIFY_SEARCH_NEW_TAB", f"query={song_query!r}")
            return f"Opened Spotify for '{song_query}', sir." if song_query else "Opened Spotify in browser, sir."
        try:
            encoded = urllib.parse.quote(song_query.strip())
            os.startfile(f"spotify:search:{encoded}")
            _tab_trace("SPOTIFY_FALLBACK_DESKTOP", f"query={song_query!r}")
            return f"Opened Spotify desktop search for {song_query}, sir."
        except Exception:
            webbrowser.open(url or SITES["spotify"]["home"])
            _tab_trace("SPOTIFY_FALLBACK_WEBBROWSER", f"url={url or SITES['spotify']['home']}")
            return f"Opened Spotify for '{song_query}', sir."

    if searching and not already_on_search:
        wait_for(
            lambda: _window_matches_search_query(win, song_query, "spotify") or "/search/" in omnibox_url(win).lower(),
            4.5,
            0.2,
        )
    cands = wait_for(lambda: spotify_candidates(win), 7.5, 0.3)
    if not cands:
        _tab_trace("SPOTIFY_NO_CANDIDATES", f"how={how} reused={already_on_search} query={song_query!r}")
        if song_query:
            return f"Opened Spotify for '{song_query}', sir, though no playable tracks appeared yet."
        return "Spotify is open, sir, though I couldn't find playable tracks on the page."

    target = pick_candidate(cands, ordinal, title)
    if target is None:
        _tab_trace("SPOTIFY_MISS_MATCH", f"title={title!r} ordinal={ordinal!r}")
        return f"I couldn't find '{title}' among the visible Spotify results, sir."

    before = _page_title(win)
    how_click = uia_activate(target["ctrl"])
    expected = spotify_play_label(target["name"])
    ok = wait_for(lambda: (lambda t: t != before and (expected.lower() in t.lower() or "\u2022" in t))(_page_title(win)),
                  2.5, 0.2)
    _tab_trace("SPOTIFY_PLAY_OUTCOME", f"expected={expected!r} confirmed={bool(ok)} click={how_click!r}")
    if ok:
        return f"Playing {expected} on Spotify, sir."
    if how_click:
        return f"Selected {expected} on Spotify, sir."
    return f"I found {expected} on Spotify, sir, though I couldn't confirm playback started."


# ----------------------------------------------------------------------------
# YouTube
# ----------------------------------------------------------------------------
def youtube_candidates(win) -> list[dict]:
    doc = page_document(win) or win
    out, seen, any_href = [], set(), False
    for l in uia_find(doc, control_type="HyperlinkControl"):
        nm = ctrl_name(l)
        href = ctrl_href(l)
        if href:
            any_href = True
        vid = extract_video_id(href)
        if not vid or not nm or vid in seen:
            continue
        seen.add(vid)
        out.append({"name": nm, "ctrl": l, "vid": vid, "offscreen": ctrl_offscreen(l)})
    if not out and not any_href:
        # Legacy href unavailable: fall back to long link names (video titles) in DOM order
        for l in uia_find(doc, control_type="HyperlinkControl"):
            nm = ctrl_name(l)
            if len(nm) > 14 and nm.lower() not in {o["name"].lower() for o in out}:
                out.append({"name": nm, "ctrl": l, "vid": "", "offscreen": ctrl_offscreen(l)})
    return prefer_visible(out)


def execute_youtube_tool(action: str, search_query: str = "", ordinal: str = "", title: str = "") -> str:
    act = (action or "").lower().strip()
    home = SITES["youtube"]["home"]
    _tab_trace("YOUTUBE_CMD", f"action={act} query={search_query!r} ordinal={ordinal!r} title={title!r}")

    if act == "open" and not search_query:
        win, how = prepare_site("youtube", home, navigate=False)
        if win is not None:
            return "YouTube is open, sir."
        if how == "new":
            return "Opened YouTube, sir."
        webbrowser.open(home)
        _tab_trace("YOUTUBE_FALLBACK_WEBBROWSER", f"url={home}")
        return "Opened YouTube in browser, sir."

    searching = bool(search_query)
    url = f"{home}/results?search_query={urllib.parse.quote(search_query.strip())}" if searching else ""
    already_on_search = False
    win = None
    how = ""
    if searching:
        existing = locate_site_window("youtube")
        if existing is not None and _window_matches_search_query(existing, search_query, "youtube"):
            win, how = existing, "existing"
            already_on_search = True
            try:
                focus_hwnd(win.NativeWindowHandle)
            except Exception:
                pass
            _tab_trace("YOUTUBE_REUSE_SEARCH", f"query={search_query!r}")
    if win is None:
        win, how = prepare_site("youtube", url or home, navigate=searching)
    if win is None:
        if how != "new":
            webbrowser.open(url or home)
            _tab_trace("YOUTUBE_FALLBACK_WEBBROWSER", f"url={url or home}")
        return f"Opened YouTube search for {search_query}, sir." if searching else "Opened YouTube, sir."

    if searching and not already_on_search:
        wait_for(
            lambda: _window_matches_search_query(win, search_query, "youtube") or "search_query=" in omnibox_url(win).lower(),
            4.5,
            0.2,
        )
    if searching and act == "search":
        _tab_trace("YOUTUBE_SEARCH_DONE", f"url={omnibox_url(win)}")
        return f"Searched YouTube for {search_query}, sir."

    cands = wait_for(lambda: youtube_candidates(win), 7.5, 0.3)
    if not cands:
        _tab_trace("YOUTUBE_NO_CANDIDATES", f"how={how} query={search_query!r}")
        return f"Opened YouTube search for {search_query}, sir." if searching else "YouTube is open, sir."
    target = pick_candidate(cands, ordinal, title)
    if target is None:
        return f"I couldn't find a video matching '{title}', sir."

    how_click = uia_activate(target["ctrl"])
    vid = target.get("vid", "")
    ok = wait_for(lambda: "/watch" in omnibox_url(win).lower() and (not vid or vid in omnibox_url(win)), 3.0, 0.2)
    short = re.sub(r"\s+\d[\d.,]*\s*(K|M|B)?\s*views.*$", "", target["name"])[:60]
    _tab_trace("YOUTUBE_PLAY_OUTCOME", f"title={short!r} vid={vid!r} confirmed={bool(ok)} click={how_click!r}")
    if ok:
        return f"Playing {short} on YouTube, sir."
    if how_click:
        return f"Clicked {short} on YouTube, sir, though playback is still loading."
    return f"I located {short} on YouTube, sir, though I couldn't open it."


# ----------------------------------------------------------------------------
# Generic click / scroll on the active window
# ----------------------------------------------------------------------------
_SHELL_CLASSES = {"Shell_TrayWnd", "Progman", "WorkerW", "Windows.UI.Core.CoreWindow"}


def _window_meta(hwnd: int) -> dict | None:
    if not IS_WIN or not hwnd or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or is_hwnd_cloaked(hwnd):
        return None
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return None
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    cls = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cls, 256)
    if not buf.value or "aeroos" in buf.value.lower() or cls.value in _SHELL_CLASSES:
        return None
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return {"hwnd": hwnd, "title": buf.value, "cls": cls.value, "pid": pid.value, "cloaked": False}


def get_target_window():
    """Active visible non-cloaked foreground/topmost window that is not Aero itself."""
    if IS_WIN:
        fg = _window_meta(user32.GetForegroundWindow())
        if fg is not None:
            return fg
    for w in list_top_windows():
        if w.get("cloaked") or (IS_WIN and user32.IsIconic(w["hwnd"])):
            continue
        if not w["title"] or "aeroos" in w["title"].lower():
            continue
        if w["cls"] in _SHELL_CLASSES:
            continue
        return w
    return None


_CLICKABLE = ("ButtonControl", "HyperlinkControl", "ListItemControl", "MenuItemControl",
              "TabItemControl", "CheckBoxControl", "RadioButtonControl", "TreeItemControl", "DataItemControl")
_INTERACTIVE_TYPES = _CLICKABLE + ("EditControl", "ComboBoxControl", "SliderControl")


def execute_ui_click_tool(target_text: str = "", ordinal: str = "", action: str = "click") -> str:
    tw = get_target_window()
    if tw is None or not HAS_UIA:
        return "I couldn't find a window to act on, sir."
    if action in ("scroll_down", "scroll_up"):
        focus_hwnd(tw["hwnd"])
        press("pgdn" if action == "scroll_down" else "pgup")
        return "Scrolled down, sir." if action == "scroll_down" else "Scrolled up, sir."

    q = (target_text or "").strip()
    ord_s = (ordinal or "").strip()
    if not q and not ord_s:
        return "Tell me which on-screen item to click, sir."

    root = _uia_ctrl_from_handle(tw["hwnd"])
    if root is None:
        return "I couldn't inspect the active window right now, sir."

    if not q and ord_s:
        title_low = (tw.get("title") or "").lower()
        url_low = omnibox_url(root).lower() if tw.get("cls") == "Chrome_WidgetWin_1" else ""
        if "youtube" in title_low or _url_matches_host(url_low, "youtube.com"):
            cands = youtube_candidates(root)
        elif "spotify" in title_low or _url_matches_host(url_low, "spotify.com"):
            cands = spotify_candidates(root)
        else:
            _, elems = collect_ui_elements(max_items=120)
            clickable_set = set(_CLICKABLE)
            cands = [e for e in elems if e.get("type") in clickable_set] or elems
        if not cands:
            return "I couldn't find clickable items in the active window, sir."
        chosen = pick_candidate(cands, ord_s)
        if chosen is None:
            return "I couldn't match that ordinal item on screen, sir."
    else:
        scope = (page_document(root) if tw["cls"] == "Chrome_WidgetWin_1" else None) or root
        cands = []
        for c in uia_find(scope, control_types=_CLICKABLE):
            nm = ctrl_name(c)
            if not nm:
                continue
            sc = title_score(q, nm)
            if sc >= 0.6 or q.lower() in nm.lower():
                cands.append({"name": nm, "ctrl": c, "offscreen": ctrl_offscreen(c), "score": sc})
        if not cands:
            return f"I couldn't find '{q}' in the active window, sir."
        vis = prefer_visible(cands)
        if ord_s:
            chosen = pick_candidate(vis, ord_s)
        else:
            chosen = max(vis, key=lambda c: (c["score"], -len(c["name"])))
        if chosen is None:
            return f"I couldn't find '{q}' in the active window, sir."
    try:
        rect = chosen.get("rect") or ctrl_rect(chosen["ctrl"])
        if rect:
            import overlay
            overlay.show_guidance(rect, title=f"Clicking {chosen['name'][:45]}", subtitle=tw["title"][:40], step="ACTING", timeout=2.5)
    except Exception:
        pass
    focus_hwnd(tw["hwnd"])
    uia_activate(chosen["ctrl"])
    return f"Clicked {chosen['name'][:40]}, sir."


# ----------------------------------------------------------------------------
# Window tiling, clipboard, Antigravity & Gemini Neon bridges
# ----------------------------------------------------------------------------
class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _monitor_work_area(hwnd: int = 0) -> tuple[int, int, int, int]:
    """Return monitor work area (wx, wy, ww, wh) for the target window's monitor via GetMonitorInfoW."""
    if not IS_WIN:
        return (0, 0, 1920, 1080)
    try:
        hmon = user32.MonitorFromWindow(hwnd, 2) if hwnd else user32.MonitorFromPoint(wintypes.POINT(0, 0), 1)
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            wx = int(mi.rcWork.left)
            wy = int(mi.rcWork.top)
            ww = int(mi.rcWork.right - mi.rcWork.left)
            wh = int(mi.rcWork.bottom - mi.rcWork.top)
            if ww > 0 and wh > 0:
                return (wx, wy, ww, wh)
    except Exception:
        pass
    w_px = int(user32.GetSystemMetrics(0)) or 1920
    h_px = int(user32.GetSystemMetrics(1)) or 1080
    return (0, 0, w_px, h_px)


def _primary_work_area() -> tuple[int, int, int, int]:
    return _monitor_work_area(0)


def _compute_window_rects(
    wx: int, wy: int, ww: int, wh: int, layout: str, count: int
) -> list[tuple[int, int, int, int]]:
    """Compute clean integer desktop coordinates from work-area dimensions."""
    if count <= 0:
        return []
    lay = (layout or "split").strip().lower()
    half_w = ww // 2
    rem_w = ww - half_w
    half_h = wh // 2
    rem_h = wh - half_h

    if lay == "cascade":
        cw = (ww * 3) // 4
        ch = (wh * 3) // 4
        step = 32
        return [(wx + i * step, wy + i * step, cw, ch) for i in range(min(count, 6))]

    if count == 1:
        return [(wx, wy, ww, wh)]

    if lay in ("split", "left_right"):
        if count == 2:
            return [(wx, wy, half_w, wh), (wx + half_w, wy, rem_w, wh)]
        # Split layout with 3+ windows: top 2 side-by-side, extras stacked/offset gently on right/bottom
        cols = min(count, 3) if count <= 3 else 2
        if count == 3:
            w_col = ww // 3
            w_last = ww - (w_col * 2)
            return [(wx, wy, w_col, wh), (wx + w_col, wy, w_col, wh), (wx + w_col * 2, wy, w_last, wh)]
        return [
            (wx, wy, half_w, half_h),
            (wx + half_w, wy, rem_w, half_h),
            (wx, wy + half_h, half_w, rem_h),
            (wx + half_w, wy + half_h, rem_w, rem_h),
        ][:min(count, 4)]

    if lay in ("three_pane", "grid") or (lay == "tile" and count == 3):
        if count == 2:
            return [(wx, wy, half_w, wh), (wx + half_w, wy, rem_w, wh)]
        return [
            (wx, wy, half_w, wh),
            (wx + half_w, wy, rem_w, half_h),
            (wx + half_w, wy + half_h, rem_w, rem_h),
        ]

    if lay == "tile":
        if count == 2:
            return [(wx, wy, half_w, wh), (wx + half_w, wy, rem_w, wh)]
        if count <= 4:
            return [
                (wx, wy, half_w, half_h),
                (wx + half_w, wy, rem_w, half_h),
                (wx, wy + half_h, half_w, rem_h),
                (wx + half_w, wy + half_h, rem_w, rem_h),
            ][:count]
        n = min(count, 9)
        cols = math.ceil(math.sqrt(n))
        rows = math.ceil(n / cols)
        cell_w = ww // cols
        cell_h = wh // rows
        out_rects = []
        for idx in range(n):
            r, c = divmod(idx, cols)
            cw = cell_w if c < cols - 1 else (ww - cell_w * (cols - 1))
            ch = cell_h if r < rows - 1 else (wh - cell_h * (rows - 1))
            out_rects.append((wx + c * cell_w, wy + r * cell_h, cw, ch))
        return out_rects

    return [(wx, wy, half_w, wh), (wx + half_w, wy, rem_w, wh)]


def _dwm_frame_insets(hwnd: int) -> tuple[int, int, int, int]:
    """Return Win11 invisible shadow border insets (left, top, right, bottom) clamped safely."""
    if not IS_WIN or not hwnd:
        return (0, 0, 0, 0)
    try:
        wr = wintypes.RECT()
        er = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(wr)):
            return (0, 0, 0, 0)
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(er), ctypes.sizeof(er))
        if res != 0:
            return (0, 0, 0, 0)
        return (
            max(0, min(20, int(er.left - wr.left))),
            max(0, min(20, int(er.top - wr.top))),
            max(0, min(20, int(wr.right - er.right))),
            max(0, min(20, int(wr.bottom - er.bottom))),
        )
    except Exception:
        return (0, 0, 0, 0)


def _place_window(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    if not IS_WIN or not hwnd:
        return
    try:
        if user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.04)
        dl, dt, dr, db = _dwm_frame_insets(hwnd)
        user32.SetWindowPos(
            hwnd,
            0,
            int(x) - dl,
            int(y) - dt,
            max(200, int(w) + dl + dr),
            max(160, int(h) + dt + db),
            0x0004 | 0x0010,
        )
    except Exception:
        pass


def arrange_windows(layout: str = "split") -> str:
    """Arrange visible non-Aero desktop windows cleanly in split, three_pane/grid, tile, cascade, or minimize_others."""
    lay = (layout or "split").strip().lower().replace("-", "_").replace(" ", "_")
    wins = _tileable_windows()
    if not wins:
        return "I couldn't find any open windows to arrange, sir."

    if lay == "minimize_others":
        focus_hwnd(wins[0]["hwnd"])
        minimized = 0
        for w in wins[1:]:
            try:
                user32.ShowWindow(w["hwnd"], 6)  # SW_MINIMIZE
                minimized += 1
            except Exception:
                pass
        return f"Focused {wins[0]['title'][:32]} and minimized {minimized} other window(s), sir."

    wx, wy, ww, wh = _monitor_work_area(wins[0]["hwnd"])
    rects = _compute_window_rects(wx, wy, ww, wh, lay, len(wins))
    if not rects:
        return "No window positions computed, sir."
    for w, (x, y, rw, rh) in zip(wins, rects):
        _place_window(w["hwnd"], x, y, rw, rh)
    label = lay.replace("_", " ")
    return f"Arranged {len(rects)} windows in {label} layout, sir."


def set_clipboard_text(text: str) -> bool:
    """Copy Unicode text to the Windows clipboard safely (freeing HGLOBAL on error)."""
    if not IS_WIN:
        return False
    txt = str(text or "")
    try:
        k32 = ctypes.windll.kernel32
        u32 = ctypes.windll.user32
        k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k32.GlobalAlloc.restype = ctypes.c_void_p
        k32.GlobalLock.argtypes = [ctypes.c_void_p]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        k32.GlobalUnlock.restype = wintypes.BOOL
        k32.GlobalFree.argtypes = [ctypes.c_void_p]
        k32.GlobalFree.restype = ctypes.c_void_p
        u32.OpenClipboard.argtypes = [wintypes.HWND]
        u32.OpenClipboard.restype = wintypes.BOOL
        u32.EmptyClipboard.restype = wintypes.BOOL
        u32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
        u32.SetClipboardData.restype = ctypes.c_void_p
        u32.CloseClipboard.restype = wintypes.BOOL

        data = (txt + "\0").encode("utf-16-le")
        hmem = k32.GlobalAlloc(0x0042, len(data))
        if hmem:
            owned_by_os = False
            try:
                ptr = k32.GlobalLock(hmem)
                if ptr:
                    try:
                        ctypes.memmove(ptr, data, len(data))
                    finally:
                        k32.GlobalUnlock(hmem)
                    if u32.OpenClipboard(None):
                        try:
                            u32.EmptyClipboard()
                            if u32.SetClipboardData(13, hmem):
                                owned_by_os = True
                                return True
                        finally:
                            u32.CloseClipboard()
            finally:
                if not owned_by_os:
                    k32.GlobalFree(hmem)
    except Exception:
        pass
    try:
        if os.path.exists(POWERSHELL_EXE):
            res = subprocess.run(
                [POWERSHELL_EXE, "-NoProfile", "-Command", "$t = [Console]::In.ReadToEnd(); Set-Clipboard -Value $t"],
                input=txt,
                text=True,
                capture_output=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
            return res.returncode == 0
    except Exception:
        pass
    return False


_LOG_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]")
_TAB_TRACE_FAIL_MARKERS = (
    "ok=False", "win_found=False", "confirmed=False", "NAV_FALLBACK",
    "LAUNCH_EXC", "LAUNCH_FAIL", "NO_CANDIDATES", "URL_UNVERIFIED",
    "NO_COMPOSER", "NEON_ERR", "BRAVE_WINDOWS | count=0",
)


def _parse_log_ts(line: str) -> float | None:
    m = _LOG_TS_RE.match(line or "")
    if not m:
        return None
    try:
        return time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return None


def _read_recent_aero_errors(max_lines: int = 12) -> list[str]:
    if not os.path.exists(COMMS_LOG_FILE):
        return []
    markers = (
        "[TOOL_ERROR]", "[AERO_ERR]", "[STT_ERR]", "[STT_WARN]",
        "[VISION_ERR]", "[VISION_WARN]", "[GROQ_ERR]", "[GEMINI_ERR]",
        "[TURN_ERR]", "[MIC_ERR]", "[TTS_ERR]", "[ANTIGRAVITY_ERR]",
        "[ANTIGRAVITY_WS_ERR]", "[LAUNCH_TAB_ERR]", "[LAUNCH_TAB_FAIL]",
    )
    try:
        with open(COMMS_LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
            tail = f.readlines()[-600:]
    except Exception:
        return []

    now = time.time()
    real_hits: list[tuple[float | None, str]] = []
    last_synthetic_idx = -10
    last_synthetic_ts: float | None = None

    for idx, raw in enumerate(tail):
        ln = raw.strip()
        if not ln:
            continue
        ts = _parse_log_ts(ln)
        if "[DEVANG]: test user query" in ln or "[DEVANG]: debug question" in ln:
            last_synthetic_idx = idx
            last_synthetic_ts = ts
            continue

        is_err = any(m in ln for m in markers)
        is_tab_fail = ("[TAB_TRACE]" in ln and any(tm in ln for tm in _TAB_TRACE_FAIL_MARKERS))
        if not (is_err or is_tab_fail):
            continue

        # Skip synthetic unit-test outage errors adjacent to `[DEVANG]: test user query`
        if "[AERO_ERR]: Connection refused" in ln and (idx - last_synthetic_idx) <= 3:
            if ts is None or last_synthetic_ts is None or abs(ts - last_synthetic_ts) <= 3.0:
                continue

        real_hits.append((ts, ln))

    if not real_hits:
        return []
    fresh = [ln for ts, ln in real_hits if ts is None or (now - ts) <= 86400.0]
    chosen = fresh if fresh else [ln for _, ln in real_hits]
    return chosen[-max_lines:]


def _send_vscode_ws(msg_payload: dict, timeout: float = 2.6) -> dict | None:
    try:
        import asyncio
        import concurrent.futures
        import websockets

        async def _run():
            for port in (8766, 8765):
                try:
                    async with websockets.connect(f"ws://127.0.0.1:{port}", open_timeout=0.8) as ws:
                        await ws.send(json.dumps(msg_payload))
                        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                        return json.loads(raw)
                except Exception:
                    continue
            return None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(lambda: asyncio.run(_run())).result(timeout=4.0)
        return asyncio.run(_run())
    except Exception:
        return None


def _resolve_agy_exe() -> str:
    if os.path.exists(AGY_EXE):
        return AGY_EXE
    return shutil.which("agy") or ""


def _find_vscode_ide_windows() -> list[dict]:
    """Find real VS Code / Antigravity IDE windows (never Brave tabs), prioritizing Antigravity."""
    matches = []
    for w in list_top_windows():
        if w["cls"] != "Chrome_WidgetWin_1":
            continue
        title = (w.get("title") or "").strip()
        if not title or "aeroos" in title.lower():
            continue
        pname = _pid_name(w["pid"])
        if pname:
            if pname in ("brave.exe", "brave", "chrome.exe", "msedge.exe"):
                continue
            is_ide = pname in ("code.exe", "code", "antigravity.exe", "antigravity", "cursor.exe")
        else:
            is_ide = title.endswith((" - Visual Studio Code", " - Antigravity", " - Cursor"))
        if is_ide:
            matches.append(w)

    def _rank(w: dict) -> tuple[int, int, int]:
        tl = (w.get("title") or "").lower()
        return (
            1 if w.get("cloaked") else 0,
            0 if "antigravity" in tl else 1,
            0 if "aero" in tl else 1,
        )

    return sorted(matches, key=_rank)


def _is_safe_antigravity_focus() -> bool:
    """Fail-closed guard: allow Ctrl+V only when focused control looks like Antigravity chat input (never editor/terminal/Explorer)."""
    if not HAS_UIA or auto is None:
        return False
    try:
        fc = auto.GetFocusedControl()
        if fc is None:
            return False
        ct = (getattr(fc, "ControlTypeName", "") or "").lower()
        cls = (getattr(fc, "ClassName", "") or "").lower()
        aid = (getattr(fc, "AutomationId", "") or "").lower()
        nm = ctrl_name(fc).lower()
        if "monaco-editor" in cls or "xterm" in cls:
            return False
        if ct in ("treeitemcontrol", "listitemcontrol", "menuitemcontrol", "tabitemcontrol", "panecontrol", "windowcontrol"):
            return False
        if re.search(r",\s*editor\b", nm) or "integrated terminal" in nm or "file explorer" in nm:
            return False
        if any(ext in nm for ext in (".py", ".js", ".ts", ".html", ".css", ".json", ".md")) and "editor" in nm:
            return False
        if ct in ("editcontrol", "documentcontrol"):
            if any(k in nm for k in ("chat", "ask", "antigravity", "agent", "message", "prompt", "instruction")) or any(
                k in aid for k in ("chat", "antigravity", "composer", "prompt", "input")
            ):
                return True
            if "find" in nm or "search" in nm or "command palette" in nm:
                return False
            # Ambiguous text area without chat cues: fail closed so Antigravity toggleChatFocus runs first
            return False
        return False
    except Exception:
        return False


def _focus_and_submit_antigravity_ide(prompt_text: str, vs_wins: list[dict] | None = None) -> tuple[bool, bool, str]:
    """Focus the VS Code / Antigravity window, verify foreground + non-editor focus, then paste & submit."""
    wins = vs_wins if vs_wins is not None else _find_vscode_ide_windows()
    if not wins:
        return False, False, "no_ide_window"
    ide_hwnd = int(wins[0]["hwnd"])
    if not focus_hwnd(ide_hwnd):
        return False, False, "focus_failed"
    if IS_WIN and user32.GetForegroundWindow() != ide_hwnd:
        return False, False, "not_foreground"

    clean = (prompt_text or "").strip()
    if not clean or clean.lower() == "ping":
        return True, False, "focused_only"

    set_clipboard_text(clean)
    time.sleep(0.22)
    if IS_WIN and user32.GetForegroundWindow() != ide_hwnd:
        return False, False, "lost_foreground"

    if not _is_safe_antigravity_focus():
        _send_vscode_ws({"action": "antigravity.toggleChatFocus", "args": ["focus"]})
        time.sleep(0.2)
        if not _is_safe_antigravity_focus():
            return True, False, "chat_not_focused"

    press("ctrl", "v")
    time.sleep(0.12)
    press("enter")
    time.sleep(0.05)
    return True, True, "submitted"


def _run_agy_cli(full_prompt: str, continue_session: bool = False) -> str:
    """Invoke headless agy.exe cleanly with DEVNULL stdin and verify it doesn't exit immediately with error."""
    agy_bin = _resolve_agy_exe()
    if not agy_bin:
        return "Antigravity bridge is offline, sir, though I copied the structured prompt to your clipboard."
    log_path = os.path.join(tempfile.gettempdir(), "aero_antigravity_cli.log")
    try:
        args = [agy_bin]
        if continue_session:
            args.append("--continue")
        args.extend(["-p", full_prompt, "--mode", "auto"])
        with open(log_path, "wb") as lf:
            proc = subprocess.Popen(
                args,
                cwd=BASE_DIR,
                stdin=subprocess.DEVNULL,
                stdout=lf,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW if IS_WIN else 0,
            )
        _log_comms_line("ANTIGRAVITY_CLI", f"pid={proc.pid} exe={agy_bin}")
        time.sleep(0.6)
        rc = proc.poll()
        if rc is not None and rc != 0:
            err_tail = ""
            try:
                err_tail = open(log_path, "r", encoding="utf-8", errors="ignore").read()[-220:].strip()
            except Exception:
                pass
            _log_comms_line("ANTIGRAVITY_ERR", f"agy rc={rc} {err_tail}")
            return f"Antigravity headless agent failed (exit {rc}); your prompt is on the clipboard, sir."
        if rc == 0:
            return "Antigravity headless agent completed the task, sir."
        return "Dispatched task to Antigravity headless agent, sir."
    except Exception as e:
        _log_comms_line("ANTIGRAVITY_ERR", str(e))
        return "Antigravity bridge is offline, sir, though I copied the structured prompt to your clipboard."


def execute_antigravity_tool(prompt: str = "", self_heal: bool = False) -> str:
    """Route coding/self-heal requests strictly to Antigravity in VS Code or headless agy.exe (never Copilot)."""
    clean_prompt = (prompt or "").strip()
    low = clean_prompt.lower()
    wants_heal = bool(self_heal) or any(
        k in low for k in ("self_heal", "self-heal", "heal", "fix", "debug", "error", "crash", "diagnose", "log")
    )
    is_review = any(k in low for k in ("review", "audit", "inspect file", "check code"))
    wants_new_conv = wants_heal or any(
        k in low for k in ("new conversation", "new chat", "fresh", "build", "create", "make me", "upgrade", "add ")
    )

    if wants_heal:
        errs = _read_recent_aero_errors()
        if errs:
            err_block = "\n".join(errs)
            full_prompt = (
                f"{clean_prompt or 'Diagnose and fix recent Aero OS runtime errors.'}\n\n"
                f"Recent diagnostics from aero_comms_history.log:\n{err_block}"
            )
        else:
            full_prompt = clean_prompt or "Inspect Aero workspace health and fix any failing checks."
    else:
        full_prompt = clean_prompt or "Focus Antigravity assistant."

    has_actionable = bool(clean_prompt) or wants_heal
    _log_comms_line("ANTIGRAVITY", f"self_heal={wants_heal} review={is_review} prompt={full_prompt[:180]}")
    set_clipboard_text(full_prompt)

    force_cli = any(k in low for k in ("headless", "cli", "agy.exe", "background repair"))
    if not force_cli:
        vs_wins = _find_vscode_ide_windows()
        if vs_wins:
            focus_hwnd(vs_wins[0]["hwnd"])

        resp = _send_vscode_ws({
            "action": "trigger_antigravity",
            "payload": full_prompt,
            "review": is_review,
            "newConversation": wants_new_conv,
        })
        if resp and resp.get("status") == "error" and "unknown action" in str(resp.get("error", "")).lower():
            # Older in-memory aero-bridge: invoke exact Antigravity command IDs directly (never trigger_chat / Copilot)
            if is_review:
                _send_vscode_ws({"action": "antigravity.addFileToChat", "args": []})
            focus_resp = _send_vscode_ws({"action": "antigravity.panel.focus", "args": []})
            _send_vscode_ws({"action": "antigravity.toggleChatFocus", "args": ["focus"]})
            if focus_resp and focus_resp.get("status") == "success":
                resp = {**focus_resp, "result": {"clipboardWritten": True, "focusedChat": True}}

        if resp and resp.get("status") == "success":
            res_obj = resp.get("result")
            if isinstance(res_obj, dict) and res_obj.get("submittedInIde"):
                return "Submitted your prompt to Antigravity in VS Code, sir."
            if has_actionable and isinstance(res_obj, dict) and res_obj.get("clipboardWritten") and vs_wins:
                _focused, submitted, detail = _focus_and_submit_antigravity_ide(full_prompt, vs_wins=vs_wins)
                if submitted:
                    _log_comms_line("ANTIGRAVITY_SUBMITTED", f"self_heal={wants_heal} detail={detail}")
                    if wants_heal:
                        return "Submitted your self-heal diagnostics to Antigravity in VS Code, sir."
                    return "Submitted your prompt to Antigravity in VS Code, sir."
            elif vs_wins:
                focus_hwnd(vs_wins[0]["hwnd"])
            return "Opened Antigravity in VS Code with your prompt ready on the clipboard, sir."

        if resp and resp.get("status") == "error":
            _log_comms_line("ANTIGRAVITY_WS_ERR", str(resp.get("error", "")))

    return _run_agy_cli(full_prompt, continue_session="continue" in low)


def execute_gemini_neon_tool(prompt: str = "") -> str:
    """Open or focus Gemini in Brave, copy prompt, and only paste/submit if Gemini composer is verified active."""
    clean_prompt = (prompt or "").strip()
    _log_comms_line("GEMINI_NEON", f"prompt={clean_prompt[:180]}")
    _tab_trace("GEMINI_NEON_OPEN", f"has_prompt={bool(clean_prompt)}")
    win, how = prepare_site("gemini", SITES["gemini"]["home"], navigate=False)

    focused = False
    if win is not None:
        try:
            focused = focus_hwnd(win.NativeWindowHandle)
        except Exception:
            focused = False

    if not clean_prompt:
        return "Gemini is open in Brave, sir."

    copied = set_clipboard_text(clean_prompt)
    if not focused or win is None or not copied:
        return "Gemini Neon is open in Brave and your prompt is on the clipboard — press Ctrl+V to paste it, sir."

    try:
        time.sleep(1.5 if how == "new" else 0.35)
        live_url = omnibox_url(win)
        if not _url_matches_host(live_url, SITES["gemini"]["host"]):
            _tab_trace("GEMINI_NEON_URL_UNVERIFIED", f"url={live_url!r}")
            return "Gemini Neon is open in Brave and your prompt is on the clipboard — press Ctrl+V to paste it, sir."

        composer_ready = False
        if HAS_UIA:
            doc = page_document(win) or win
            for ctrl in uia_find(doc, control_types=("EditControl", "DocumentControl")):
                nm = ctrl_name(ctrl).lower()
                if any(k in nm for k in ("prompt", "gemini", "ask", "message", "enter")):
                    if uia_activate(ctrl):
                        composer_ready = True
                        time.sleep(0.1)
                        break
        if not composer_ready:
            _tab_trace("GEMINI_NEON_NO_COMPOSER", f"url={live_url!r}")
            return "Gemini Neon is open in Brave and your prompt is on the clipboard — press Ctrl+V to paste it, sir."

        press("ctrl", "v")
        time.sleep(0.15)
        press("enter")
        _tab_trace("GEMINI_NEON_SUBMITTED", f"url={live_url!r}")
        return "Sent your prompt to Gemini in Brave, sir."
    except Exception as e:
        _tab_trace("GEMINI_NEON_ERR", str(e))
        return "Gemini Neon is open in Brave and your prompt is on the clipboard — press Ctrl+V to paste it, sir."


# ----------------------------------------------------------------------------
# OS control
# ----------------------------------------------------------------------------
def execute_os_tool(action: str, target: str = "") -> str:
    act = (action or "").lower().strip()
    if act == "new_tab":
        url = normalize_url(target) if (target or "").strip() else "https://www.google.com"
        _tab_trace("OS_TAB_CMD", f"action=new_tab url={url}")
        launch_brave_new_tab(url, dedup=False)
        return "Opened a new tab, sir."
    chords = {
        "close_tab": (("ctrl", "w"), "Closed the active tab, sir."),
        "next_tab": (("ctrl", "tab"), "Next tab, sir."),
        "prev_tab": (("ctrl", "shift", "tab"), "Previous tab, sir."),
        "next_desktop": (("win", "ctrl", "right"), "Next desktop, sir."),
        "prev_desktop": (("win", "ctrl", "left"), "Previous desktop, sir."),
    }
    if act in chords:
        if "tab" in act:
            _tab_trace("OS_TAB_CMD", f"action={act}")
        press(*chords[act][0])
        return chords[act][1]
    if act == "switch_window":
        if target:
            wins = find_windows_by_title(target)
            if wins and focus_hwnd(wins[0]["hwnd"]):
                return f"Focused {target}, sir."
            return f"I couldn't find a window named {target}, sir."
        press("alt", "tab")
        return "Switched window, sir."
    if act in ("volume_up", "volume_down"):
        for _ in range(5):
            press("volup" if act == "volume_up" else "voldown")
        return "Volume up, sir." if act == "volume_up" else "Volume down, sir."
    if act == "volume_mute":
        press("mute")
        return "Toggled mute, sir."
    if act in ("arrange_windows", "tile_windows", "split_windows", "arrange"):
        lay = (target or "").strip() or ("tile" if "tile" in act else "split")
        return arrange_windows(lay)
    if act in ("three_pane", "grid", "cascade", "minimize_others"):
        return arrange_windows(act)
    if "brightness" in act:
        m = re.search(r"(\d+)", str(target))
        val = max(0, min(100, int(m.group(1)))) if m else (80 if "up" in act else 30)
        res = subprocess.run([POWERSHELL_EXE, "-NoProfile", "-Command",
                              f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1,{val})"],
                             capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
        if res.returncode == 0 and not res.stderr.strip():
            return f"Brightness set to {val} percent, sir."
        return "I couldn't adjust display brightness on this monitor, sir."
    return f"I don't know the OS action {act}, sir."


_DANGEROUS = re.compile(r"\b(remove-item|rm|rmdir|del|erase|format|diskpart|stop-computer|restart-computer|"
                        r"shutdown|reg\s+delete|remove-itemproperty|clear-disk|set-executionpolicy)\b", re.I)


def execute_subagent_tool(department: str, command: str) -> str:
    dept = (department or "").upper().strip()
    if dept == "SENTINEL":
        if _DANGEROUS.search(command):
            return "Sentinel refused: that command looks destructive. Run it yourself if you mean it, sir."
        try:
            res = subprocess.run([POWERSHELL_EXE, "-NoProfile", "-Command", command], capture_output=True,
                                 text=True, timeout=15, creationflags=CREATE_NO_WINDOW)
            out = (res.stdout + "\n" + res.stderr).strip()[:300]
            return f"Sentinel finished: {out or 'success'}."
        except Exception as e:
            return f"Sentinel error: {e}"
    if dept in ("NOVA", "ANTIGRAVITY"):
        low = (command or "").lower()
        self_heal = any(k in low for k in ("self_heal", "self-heal", "heal", "fix", "debug", "error", "crash", "diagnose"))
        return execute_antigravity_tool(command, self_heal=self_heal)
    if dept in ("GEMINI", "GEMINI_NEON"):
        return execute_gemini_neon_tool(command)
    return f"{dept} finished the task, sir."


# ----------------------------------------------------------------------------
# Screen capture, UIA box lookup & click-through visual guidance
# ----------------------------------------------------------------------------
def ctrl_rect(c) -> list[int] | None:
    """Return live UIA [left, top, right, bottom] integer bounds if non-empty."""
    try:
        r = c.BoundingRectangle
        vals = [int(r.left), int(r.top), int(r.right), int(r.bottom)]
        if vals[2] > vals[0] and vals[3] > vals[1]:
            return vals
    except Exception:
        pass
    return None


def capture_screen_b64(max_width: int = 1280) -> tuple[str, int, int]:
    """Capture primary monitor via mss and return (jpeg_base64, width, height)."""
    import mss
    from PIL import Image

    with mss.mss() as sct:
        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        raw = sct.grab(mon)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    orig_w, orig_h = img.size
    if orig_w > max_width:
        ratio = max_width / float(orig_w)
        img = img.resize((max_width, max(1, int(orig_h * ratio))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode("ascii"), orig_w, orig_h


def collect_ui_elements(max_items: int = 75) -> tuple[dict | None, list[dict]]:
    """Collect visible named UI elements + live BoundingRectangles in the topmost non-Aero window."""
    tw = get_target_window()
    if tw is None or not HAS_UIA:
        return tw, []
    root = _uia_ctrl_from_handle(tw["hwnd"])
    if root is None:
        return tw, []
    scope = (page_document(root) if tw["cls"] == "Chrome_WidgetWin_1" else None) or root
    out: list[dict] = []
    seen_keys: set[tuple[str, tuple[int, ...]]] = set()
    for c in uia_find(scope, control_types=_INTERACTIVE_TYPES):
        if ctrl_offscreen(c):
            continue
        nm = ctrl_name(c)
        if not nm:
            continue
        rect = ctrl_rect(c)
        if not rect:
            continue
        key = (nm[:60], tuple(rect))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        ct = getattr(c, "ControlTypeName", "Control")
        out.append({"name": nm[:80], "type": ct, "rect": rect, "ctrl": c, "offscreen": False})
        if len(out) >= max_items:
            break
    return tw, out


def summarize_ui_context(limit: int = 28) -> str:
    """Short textual summary of active window + visible UI element labels for vision grounding."""
    tw, elems = collect_ui_elements(max_items=limit)
    if not tw:
        return "No active desktop window."
    labels = [e["name"] for e in elems[:limit]]
    return f"Active window: {tw['title'][:70]}\nVisible controls: " + ", ".join(labels)


def execute_screen_guide_tool(
    target_text: str = "",
    instruction: str = "",
    step_label: str = "STEP 1",
    ordinal: str = "",
    action: str = "point",
) -> str:
    """Highlight and point at a live UIA element using the click-through guidance overlay."""
    import overlay

    act = (action or "point").lower().strip()
    if act == "clear":
        overlay.clear_guidance()
        return "Cleared the on-screen guide, sir."

    q = (target_text or "").strip()
    if not q:
        return "Tell me which element to point out on screen, sir."

    tw, elems = collect_ui_elements(max_items=140)
    if tw is None:
        return "I couldn't find an active window to guide on, sir."
    matches = []
    for e in elems:
        sc = title_score(q, e["name"])
        if sc >= 0.55 or q.lower() in e["name"].lower():
            matches.append({**e, "score": sc})
    if not matches:
        return f"I couldn't locate '{q}' in {tw['title'][:36]}, sir."
    chosen = pick_candidate(matches, ordinal) if ordinal.strip() else max(matches, key=lambda m: (m["score"], -len(m["name"])))
    title = instruction.strip() or f"Click {chosen['name'][:46]}"
    shown = overlay.show_guidance(
        chosen["rect"],
        title=title,
        subtitle=f"In {tw['title'][:40]}",
        step=step_label or "POINTING",
        timeout=8.0,
    )
    if not shown:
        return f"Located {chosen['name'][:40]} in {tw['title'][:30]}, though the overlay could not display, sir."
    return f"Highlighting {chosen['name'][:40]} on screen, sir."


# ----------------------------------------------------------------------------
# Unicode typing, Windows app launching, screenshots, lock screen
# ----------------------------------------------------------------------------
def type_text(text: str) -> bool:
    """Send arbitrary Unicode text (including non-BMP chars) to the active window via Win32 SendInput."""
    if not IS_WIN or not text:
        return False
    clean = text.replace("\r\n", "\n")
    for ch in clean:
        if ch == "\n":
            press("enter")
            continue
        if ch == "\t":
            press("tab")
            continue
        raw = ch.encode("utf-16-le")
        events = []
        for idx in range(0, len(raw), 2):
            unit = int.from_bytes(raw[idx:idx + 2], "little")
            events.append(_INPUT(type=_INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(0, unit, _KEYEVENTF_UNICODE, 0, OUR_TAG))))
            events.append(_INPUT(type=_INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(0, unit, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP, 0, OUR_TAG))))
        arr = (_INPUT * len(events))(*events)
        user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))
        time.sleep(0.012)
    return True


_APP_ALIASES = {
    "notepad": "notepad.exe",
    "notes": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "paint": "mspaint.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "files": "explorer.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "powershell": POWERSHELL_EXE,
    "task manager": "taskmgr.exe",
    "settings": "ms-settings:",
    "camera": "microsoft.windows.camera:",
    "clock": "ms-clock:",
    "calendar": "outlookcal:",
    "mail": "mailto:",
    "brave": get_brave_path(),
    "chrome": "chrome.exe",
    "edge": "msedge.exe",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "spotify": "spotify:",
    "discord": "discord:",
    "snipping tool": "explorer.exe ms-screenclip:",
    "control panel": "control.exe",
}


def discover_start_menu_apps() -> list[dict]:
    """Scan Windows Start Menu folders for installed .lnk / .url shortcuts."""
    roots = [
        os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs"),
        os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs"),
    ]
    found: list[dict] = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, _, filenames in os.walk(root):
            for fn in filenames:
                if fn.lower().endswith((".lnk", ".url", ".appref-ms")):
                    stem = os.path.splitext(fn)[0]
                    if any(skip in stem.lower() for skip in ("uninstall", "readme", "release notes")):
                        continue
                    found.append({"name": stem, "path": os.path.join(dirpath, fn)})
                    if len(found) >= 600:
                        return found
    return found


_BROWSER_EXES = ("brave.exe", "brave", "chrome.exe", "chrome", "msedge.exe", "msedge")


def _all_browser_windows() -> list[tuple[dict, object]]:
    """Return all browser windows across all desktops sorted current-desktop & unminimized first."""
    cands = []
    for w in list_top_windows():
        title = (w.get("title") or "").strip()
        if not title or "aeroos" in title.lower():
            continue
        tlow = title.lower()
        if tlow.startswith("devtools"):
            continue
        pname = _pid_name(w.get("pid", 0))
        is_browser = (
            pname in _BROWSER_EXES
            or ("chrome_widgetwin" in (w.get("cls") or "").lower() and any(b in tlow for b in ("- brave", "- google chrome", "- microsoft edge")))
        )
        if not is_browser:
            continue
        iconic = bool(IS_WIN and user32.IsIconic(w["hwnd"]))
        if not iconic:
            rect = _hwnd_rect(w["hwnd"])
            if not rect or (rect[2] - rect[0]) < 120 or (rect[3] - rect[1]) < 80:
                continue
        cands.append((w, iconic))
    cands.sort(key=lambda item: (1 if item[0].get("cloaked") else 0, 1 if item[1] else 0))
    out: list[tuple[dict, object]] = []
    for w, _iconic in cands:
        try:
            ctrl = _uia_ctrl_from_handle(w["hwnd"])
            if ctrl is not None:
                out.append((w, ctrl))
        except Exception:
            continue
    return out


def _resolve_app_exe_stems(app_name: str) -> set[str]:
    ql = (app_name or "").strip().lower()
    stems: set[str] = set()
    if ql:
        stems.add(re.sub(r"\.exe$", "", ql))
    cmd = _APP_ALIASES.get(ql, "")
    if cmd and not cmd.endswith(":"):
        first = shlex.split(cmd, posix=False)[0] if " " in cmd else cmd
        base = os.path.basename(first).lower()
        if base:
            stems.add(re.sub(r"\.exe$", "", base))
    if ql in ("vscode", "vs code", "visual studio code"):
        stems.add("code")
    return stems


def find_existing_open_target(kind: str, target: str) -> dict | None:
    """Check across all desktops, windows, and browser tabs whether target is already open."""
    if not IS_WIN:
        return None
    k = (kind or "").strip().lower()
    raw = (target or "").strip()
    if not raw:
        return None

    if k == "app":
        ql = raw.lower()
        stems = _resolve_app_exe_stems(raw)
        cands: list[tuple[int, dict]] = []
        for w in list_top_windows():
            title = (w.get("title") or "").strip()
            if not title or "aeroos" in title.lower():
                continue
            tlow = title.lower()
            pname = _pid_name(w.get("pid", 0))
            pstem = re.sub(r"\.exe$", "", pname)
            if ql == "antigravity" and "antigravity" not in tlow and pstem != "antigravity":
                continue
            if ql in ("vscode", "vs code", "visual studio code") and "antigravity" in tlow:
                continue
            exe_hit = bool(pstem and pstem in stems)
            word_hit = bool(re.search(r"\b" + re.escape(ql) + r"\b", tlow)) or title_score(ql, tlow) >= 0.72
            if exe_hit or word_hit:
                iconic = bool(user32.IsIconic(w["hwnd"]))
                rank = (1 if w.get("cloaked") else 0) * 4 + (1 if iconic else 0) * 2 + (0 if exe_hit else 1)
                cands.append((rank, {
                    "kind": "app",
                    "target": raw,
                    "hwnd": w["hwnd"],
                    "title": title,
                    "other_desktop": bool(w.get("cloaked")),
                    "minimized": iconic,
                    "label": raw,
                }))
        if cands:
            cands.sort(key=lambda item: item[0])
            return cands[0][1]
        return None

    # URL or known site check (scans active omnibox & tab titles without stealing active tab)
    site_cfg = SITES.get(ql := raw.lower(), {})
    url_str = site_cfg.get("home") or normalize_url(raw)
    try:
        parsed = urllib.parse.urlparse(url_str)
        hn = (parsed.hostname or "").lower().rstrip(".")
        path_slug = next((p.lower() for p in parsed.path.split("/") if len(p) >= 3), "")
    except Exception:
        hn, path_slug = ql, ""
    stem = re.sub(r"^(?:www|open|app|mail|m)\.", "", hn).split(".")[0] if hn else ql
    hints = tuple(dict.fromkeys([h for h in (hn, stem, *(site_cfg.get("hints", ()))) if h and len(h) >= 3]))

    for w, ctrl in _all_browser_windows():
        u = omnibox_url(ctrl).lower()
        t = _page_title(ctrl).lower()
        wt = (w.get("title") or "").lower()
        if u and hn and _url_matches_host(u, hn):
            return {
                "kind": k,
                "target": raw,
                "url": url_str,
                "hwnd": w["hwnd"],
                "title": _page_title(ctrl) or w.get("title", ""),
                "tab_name": _page_title(ctrl) or "",
                "other_desktop": bool(w.get("cloaked")),
                "label": raw if k == "site" else (hn or raw),
            }
        # Probe background tab strip names without switching active tab!
        for tb in tab_items(ctrl):
            nm = ctrl_name(tb).strip()
            nm_low = nm.lower()
            if not nm_low:
                continue
            if path_slug and path_slug in nm_low and (stem in nm_low or hn in nm_low):
                matched_tab = True
            elif any(h in nm_low for h in (hn,) if h):
                matched_tab = True
            elif stem and re.search(r"\b" + re.escape(stem) + r"\b", nm_low) and not any(doc_w in nm_low for doc_w in ("api docs", "developer", "documentation")):
                matched_tab = True
            else:
                matched_tab = False
            if matched_tab:
                return {
                    "kind": k,
                    "target": raw,
                    "url": url_str,
                    "hwnd": w["hwnd"],
                    "title": nm,
                    "tab_name": nm,
                    "other_desktop": bool(w.get("cloaked")),
                    "label": raw if k == "site" else (hn or raw),
                }
        if not u and any(re.search(r"\b" + re.escape(h) + r"\b", wt) for h in hints):
            return {
                "kind": k,
                "target": raw,
                "url": url_str,
                "hwnd": w["hwnd"],
                "title": w.get("title", ""),
                "tab_name": "",
                "other_desktop": bool(w.get("cloaked")),
                "label": raw if k == "site" else (hn or raw),
            }

    # For site aliases (like 'spotify'), also check desktop app window
    if k == "site" and stem:
        app_hit = find_existing_open_target("app", raw)
        if app_hit:
            return app_hit
    return None


def activate_existing_open_target(match: dict | None) -> str:
    """Switch desktop (if needed), focus window, and select matching browser tab."""
    if not match or not IS_WIN:
        return "I couldn't find that open window anymore."
    hwnd = int(match.get("hwnd") or 0)
    label = str(match.get("tab_name") or match.get("title") or match.get("label") or "that window")
    if match.get("other_desktop") and hwnd:
        try:
            import pyvda
            pyvda.AppView(hwnd).desktop.go()
            time.sleep(0.15)
        except Exception:
            pass
    if hwnd:
        focus_hwnd(hwnd)
    tab_name = str(match.get("tab_name") or "").strip()
    if tab_name and hwnd:
        try:
            ctrl = _uia_ctrl_from_handle(hwnd)
            if ctrl is not None:
                tabs = tab_items(ctrl)
                exact = next((t for t in tabs if ctrl_name(t).strip() == tab_name), None)
                if exact is None:
                    tl = tab_name.lower()
                    exact = next((t for t in tabs if tl in ctrl_name(t).strip().lower()), None)
                if exact is not None:
                    select_tab(exact)
        except Exception:
            pass
    kind_noun = "tab" if tab_name else "window"
    return f"Switched to your open {kind_noun} ({label[:48]})."


def launch_app(app_name: str, force_new_window: bool = False) -> str:
    """Launch a Windows application by alias, Start Menu shortcut fuzzy match, or URI."""
    q = (app_name or "").strip()
    if not q:
        return "Tell me which app to open, sir."
    ql = q.lower()
    if ql in _APP_ALIASES:
        cmd = get_brave_path() if ql == "brave" else _APP_ALIASES[ql]
        try:
            if cmd.endswith(":"):
                os.startfile(cmd)
            elif os.path.exists(cmd):
                args_list = [cmd, "--new-window"] if (force_new_window and ql in ("brave", "chrome", "edge")) else [cmd]
                subprocess.Popen(args_list, creationflags=CREATE_NO_WINDOW)
            else:
                parts = shlex.split(cmd, posix=False)
                if force_new_window and ql in ("brave", "chrome", "edge", "vscode", "vs code", "visual studio code"):
                    parts.append("--new-window")
                subprocess.Popen(parts, creationflags=CREATE_NO_WINDOW)
            return f"Opened {q}, sir."
        except Exception as e:
            return f"I couldn't open {q}: {e}"

    apps = discover_start_menu_apps()
    if apps:
        best = pick_candidate(apps, title=q)
        if best:
            try:
                os.startfile(best["path"])
                return f"Opened {best['name']}, sir."
            except Exception as e:
                return f"I couldn't open {best['name']}: {e}"

    if not re.match(r"^[A-Za-z0-9 ._\-]+$", q):
        return f"I couldn't safely resolve app '{q}', sir."
    try:
        subprocess.Popen(["cmd", "/c", "start", "", q], creationflags=CREATE_NO_WINDOW)
        return f"Tried opening {q}, sir."
    except Exception as e:
        return f"I couldn't open {q}: {e}"


def take_screenshot() -> str:
    """Capture desktop screenshot into Pictures/Aero_Screenshots and return file path."""
    import mss
    from PIL import Image

    pics = os.path.expandvars(r"%USERPROFILE%\Pictures")
    base_dir = pics if os.path.isdir(pics) else os.getcwd()
    out_dir = os.path.join(base_dir, "Aero_Screenshots")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"aero_{time.strftime('%Y%m%d_%H%M%S')}.png")
    with mss.mss() as sct:
        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        raw = sct.grab(mon)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        img.save(path, format="PNG")
    return path


def lock_workstation() -> str:
    """Lock the Windows workstation."""
    if IS_WIN:
        try:
            ctypes.windll.user32.LockWorkStation()
            return "Laptop locked, sir."
        except Exception as e:
            return f"Failed to lock workstation: {e}"
    return "Lock screen is only supported on Windows, sir."


def ensure_active_editable_focus(timeout_s: float = 1.4) -> bool:
    """Generically ensure an editable text box / composer in the active window is ready before typing (zero hardcoding)."""
    if not HAS_UIA or auto is None or not IS_WIN:
        return False

    def _is_writable_focus() -> bool:
        try:
            fc = auto.GetFocusedControl()
            if fc is None:
                return False
            ct = (getattr(fc, "ControlTypeName", "") or "").lower()
            cls = (getattr(fc, "ClassName", "") or "").lower()
            if "omnibox" in cls:
                return False
            if ct in ("editcontrol", "comboboxcontrol"):
                return True
            if ct == "documentcontrol":
                # Focused contenteditable web/app surface is valid only when it isn't readonly root page body
                try:
                    vp = fc.GetValuePattern()
                    if vp is not None and not getattr(vp, "IsReadOnly", False):
                        return True
                except Exception:
                    pass
                nm = ctrl_name(fc).lower()
                if any(k in nm for k in ("ask", "message", "chat", "type", "prompt", "compose", "reply", "search", "comment", "note", "editor")):
                    return True
        except Exception:
            pass
        return False

    deadline = time.time() + max(0.2, timeout_s)
    while time.time() < deadline:
        if _is_writable_focus():
            return True
        tw = get_target_window()
        if tw is not None:
            root = _uia_ctrl_from_handle(tw["hwnd"])
            scope = (page_document(root) if root and tw["cls"] == "Chrome_WidgetWin_1" else None) or root
            if scope is not None:
                cands = []
                for e in uia_find(scope, control_types=("EditControl", "ComboBoxControl", "DocumentControl")):
                    if e is scope or ctrl_offscreen(e):
                        continue
                    ct = (getattr(e, "ControlTypeName", "") or "").lower()
                    if ct == "documentcontrol":
                        # Only accept nested contenteditable DocumentControl (not readonly browser wrapper)
                        is_editable_doc = False
                        try:
                            vp = e.GetValuePattern()
                            if vp is not None and not getattr(vp, "IsReadOnly", True):
                                is_editable_doc = True
                        except Exception:
                            pass
                        nm_doc = ctrl_name(e).lower()
                        if not is_editable_doc and not any(
                            k in nm_doc for k in ("ask", "message", "prompt", "chat", "compose", "reply", "comment", "editor")
                        ):
                            continue
                    rect = ctrl_rect(e)
                    if not rect:
                        continue
                    cls = (getattr(e, "ClassName", "") or "").lower()
                    if "omnibox" in cls:
                        continue
                    nm = ctrl_name(e).lower()
                    w = rect[2] - rect[0]
                    h = rect[3] - rect[1]
                    if w < 60 or h < 14:
                        continue
                    # Score main composers/inputs higher by size & prompt/search keywords (completely site-agnostic)
                    score = min(300, w // 4 + h)
                    if any(k in nm for k in ("ask", "message", "prompt", "chat", "reply", "search", "compose", "comment", "input", "type")):
                        score += 220
                    if "find" in nm or "filter" in nm:
                        score -= 180
                    cands.append((score, e))
                if cands:
                    cands.sort(key=lambda t: t[0], reverse=True)
                    best = cands[0][1]
                    try:
                        best.SetFocus()
                    except Exception:
                        pass
                    if uia_activate(best):
                        time.sleep(0.06)
                        return True
        time.sleep(0.12)
    return _is_writable_focus()


def execute_app_tool(action: str, target: str = "", text: str = "") -> str:
    """Handle desktop app launching, Unicode typing, hotkey chords, screenshots, and locking."""
    act = (action or "").lower().strip()
    if act == "launch":
        return launch_app(target)
    if act == "type":
        if target:
            wins = wait_for(lambda: find_windows_by_title(target), 0.9, 0.15)
            if not wins or not focus_hwnd(wins[0]["hwnd"]):
                return f"I couldn't find or focus {target} to type into, sir."
        if not text:
            return "Tell me what text to type, sir."
        if not target:
            focused_ok = False
            try:
                focused_ok = bool(ensure_active_editable_focus(timeout_s=1.2))
            except Exception:
                focused_ok = False
            if not focused_ok and IS_WIN:
                try:
                    fg = ctypes.windll.user32.GetForegroundWindow()
                    p = wintypes.DWORD()
                    ctypes.windll.user32.GetWindowThreadProcessId(fg, ctypes.byref(p))
                    pname = _pid_name(p.value)
                    if pname in ("brave.exe", "chrome.exe", "msedge.exe", "firefox.exe", "opera.exe"):
                        return "I couldn't find an active text box on this page to type into, sir."
                except Exception:
                    pass
        if type_text(text):
            return "Typed that, sir."
        return "I couldn't send keyboard input here, sir."
    if act == "hotkey":
        spec = (target or text).strip().lower()
        parts = [p.strip() for p in re.split(r"\s+|\+", spec)] if "+" in spec else [p.strip() for p in spec.split()]
        if not parts or any(not p or p not in VK for p in parts):
            return f"Unknown key combination '{target or text}', sir."
        press(*parts)
        return f"Pressed {'+'.join(parts)}, sir."
    if act == "screenshot":
        path = take_screenshot()
        return f"Saved screenshot to {os.path.basename(path)}, sir."
    if act == "lock":
        return lock_workstation()
    return f"Unknown desktop action {act}, sir."


# ----------------------------------------------------------------------------
# File search & open
# ----------------------------------------------------------------------------
_SKIP_DIRS = {"node_modules", ".git", "__pycache__", "venv", ".venv", "$recycle.bin", "appdata"}


def default_search_roots() -> list[str]:
    roots = []
    candidates = (
        r"%USERPROFILE%\Desktop", r"%OneDrive%\Desktop",
        r"%USERPROFILE%\Documents", r"%OneDrive%\Documents",
        r"%USERPROFILE%\Downloads",
        r"%USERPROFILE%\Pictures", r"%OneDrive%\Pictures",
    )
    for env_path in candidates:
        p = os.path.expandvars(env_path)
        if p and "%" not in p and os.path.isdir(p) and p not in roots:
            roots.append(p)
    cwd = os.getcwd()
    if cwd not in roots and os.path.isdir(cwd):
        roots.append(cwd)
    return roots


def search_files(query: str, roots: list[str] | None = None, max_depth: int = 4, limit: int = 8) -> list[dict]:
    """Search common user directories for files or folders matching query."""
    q = (query or "").strip()
    if not q:
        return []
    ql = q.lower()
    scored: list[tuple[float, dict]] = []
    per_root_cap = 1800
    for root in (roots or default_search_roots()):
        scanned = 0
        base_depth = root.rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() not in _SKIP_DIRS]
            if depth >= max_depth:
                dirnames[:] = []
            for name in filenames + dirnames:
                scanned += 1
                sc = title_score(q, name)
                if ql in name.lower():
                    sc = max(sc, 0.85 if name.lower().startswith(ql) else 0.72)
                if sc >= 0.52:
                    full = os.path.join(dirpath, name)
                    scored.append((sc, {"name": name, "path": full, "is_dir": os.path.isdir(full), "score": round(sc, 3)}))
                if scanned >= per_root_cap:
                    break
            if scanned >= per_root_cap:
                break
    scored.sort(key=lambda t: (-t[0], len(t[1]["path"])))
    return [item for _, item in scored[:limit]]


def execute_file_tool(action: str, query: str = "", ordinal: str = "") -> str:
    """Find or open files/folders across Desktop, Documents, Downloads, and workspace."""
    act = (action or "find").lower().strip()
    hits = search_files(query)
    if not hits:
        return f"I couldn't find any file matching '{query}', sir."
    if act == "find":
        names = ", ".join(h["name"] for h in hits[:4])
        return f"I found {len(hits)} matches: {names}."
    if act in ("open", "reveal"):
        idx = resolve_ordinal(ordinal, len(hits))
        target = hits[idx]
        if IS_WIN:
            if act == "reveal":
                subprocess.Popen(f'explorer.exe /select,"{target["path"]}"', creationflags=CREATE_NO_WINDOW)
                return f"Revealed {target['name']} in Explorer, sir."
            os.startfile(target["path"])
        else:
            webbrowser.open("file://" + target["path"])
        return f"Opened {target['name']}, sir."
    return f"Unknown file action {act}, sir."


def execute_web_tool(action: str, query: str = "", to: str = "", subject: str = "", body: str = "") -> str:
    """Open websites, run Google searches, or draft emails in Brave."""
    act = (action or "").lower().strip()
    if act == "open_url":
        url = normalize_url(query)
        _tab_trace("WEB_CMD", f"action=open_url url={url}")
        launch_brave_new_tab(url)
        time.sleep(0.35)
        return f"Opened {urllib.parse.urlparse(url).netloc or url}, sir."
    if act == "google_search":
        q = (query or "").strip()
        if not q:
            return "Tell me what to search for on Google, sir."
        url = f"https://www.google.com/search?q={urllib.parse.quote_plus(q)}"
        _tab_trace("WEB_CMD", f"action=google_search url={url}")
        launch_brave_new_tab(url)
        return f"Searched Google for {q}, sir."
    if act == "draft_email":
        params = {"view": "cm", "fs": "1"}
        if to:
            params["to"] = to
        if subject:
            params["su"] = subject
        if body:
            params["body"] = body
        url = "https://mail.google.com/mail/?" + urllib.parse.urlencode(params)
        _tab_trace("WEB_CMD", f"action=draft_email url={url}")
        launch_brave_new_tab(url)
        who = to or "your recipient"
        return f"Opened an email draft to {who}, sir."
    return f"Unknown web action {act}, sir."


# ----------------------------------------------------------------------------
# Persistent notes, talking timers & system telemetry
# ----------------------------------------------------------------------------
NOTES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aero_notes.json")
_notes_lock = threading.Lock()
_timers_lock = threading.Lock()
_TIMERS: dict[str, dict] = {}
_timer_counter = 0
_timer_callbacks: list = []


def _load_notes() -> list[dict]:
    if not os.path.exists(NOTES_FILE):
        return []
    try:
        with open(NOTES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_notes(notes: list[dict]) -> None:
    with open(NOTES_FILE, "w", encoding="utf-8") as f:
        json.dump(notes[-100:], f, indent=2)


def execute_notes_tool(action: str, content: str = "", index: int = 0) -> str:
    """Take, read, list, or clear quick persistent notes."""
    act = (action or "list").lower().strip()
    with _notes_lock:
        notes = _load_notes()
        if act == "add":
            txt = (content or "").strip()
            if not txt:
                return "Tell me what note to save, sir."
            notes.append({"text": txt, "ts": time.strftime("%Y-%m-%d %H:%M")})
            _save_notes(notes)
            return f"Saved note: {txt}, sir."
        if act in ("list", "read"):
            if not notes:
                return "You have no saved notes, sir."
            start = max(0, len(notes) - 4)
            recent = notes[start:]
            lines = [f"{start + i + 1}. {n['text']}" for i, n in enumerate(recent)]
            return f"You have {len(notes)} notes. Latest: " + " ".join(lines)
        if act == "delete":
            if not notes:
                return "There are no notes to delete, sir."
            pos = len(notes) - 1 if index <= 0 else max(0, min(len(notes) - 1, index - 1))
            removed = notes.pop(pos)
            _save_notes(notes)
            return f"Deleted note '{removed['text'][:40]}', sir."
        if act == "clear":
            _save_notes([])
            return "Cleared all notes, sir."
    return f"Unknown notes action {act}, sir."


def parse_duration_seconds(duration_text: str = "", explicit_seconds: int = 0) -> int:
    """Parse explicit seconds or phrases like '2 minutes 30 seconds' / '1h30m' into total seconds."""
    if explicit_seconds and int(explicit_seconds) > 0:
        return min(86400, int(explicit_seconds))
    s = (duration_text or "").lower()
    if not s:
        return 0
    total = 0.0
    for val, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])", s):
        n = float(val)
        if unit.startswith("h"):
            total += n * 3600
        elif unit.startswith("m"):
            total += n * 60
        else:
            total += n
    if total > 0:
        return min(86400, max(1, int(round(total))))
    m = re.search(r"(\d+)", s)
    return min(86400, max(1, int(m.group(1)))) if m else 0


def register_timer_callback(fn) -> None:
    """Register callback(label, seconds) invoked when any talking timer completes."""
    if fn not in _timer_callbacks:
        _timer_callbacks.append(fn)


def get_active_timers() -> list[dict]:
    """Return active timers sorted by soonest expiry with remaining seconds."""
    now = time.time()
    with _timers_lock:
        active = []
        for tid, info in list(_TIMERS.items()):
            rem = info["ends_at"] - now
            if rem <= 0:
                continue
            active.append({"id": tid, "label": info["label"], "remaining": max(1, int(-(-rem // 1)))})
    active.sort(key=lambda t: t["remaining"])
    return active


def _fire_timer(tid: str, label: str, secs: int) -> None:
    with _timers_lock:
        _TIMERS.pop(tid, None)
    for cb in list(_timer_callbacks):
        try:
            cb(label, secs)
        except Exception:
            pass


def execute_timer_tool(action: str, label: str = "", seconds: int = 0, duration_text: str = "") -> str:
    """Start, inspect, or cancel talking timers."""
    global _timer_counter
    act = (action or "set").lower().strip()
    if act == "set":
        secs = parse_duration_seconds(duration_text, seconds)
        if secs <= 0:
            return "Tell me how long to set the timer for, sir."
        clean_label = (label or f"{secs}s timer").strip()[:40]
        with _timers_lock:
            _timer_counter += 1
            tid = f"t{_timer_counter}"
            t = threading.Timer(secs, _fire_timer, args=(tid, clean_label, secs))
            t.daemon = True
            _TIMERS[tid] = {"label": clean_label, "ends_at": time.time() + secs, "timer": t}
            t.start()
        if secs >= 60:
            mins, rem = divmod(secs, 60)
            span = f"{mins} minutes" + (f" {rem} seconds" if rem else "")
        else:
            span = f"{secs} seconds"
        return f"Timer set for {span}, sir. I'll announce when {clean_label} finishes."
    if act == "list":
        active = get_active_timers()
        if not active:
            return "You have no active timers, sir."
        parts = [f"{t['label']} ({t['remaining']}s left)" for t in active]
        return "Active timers: " + ", ".join(parts) + "."
    if act == "cancel":
        with _timers_lock:
            cancelled = 0
            for tid, info in list(_TIMERS.items()):
                if not label or label.lower() in info["label"].lower():
                    info["timer"].cancel()
                    _TIMERS.pop(tid, None)
                    cancelled += 1
        return f"Cancelled {cancelled} timer(s), sir." if cancelled else "No matching active timer found, sir."
    return f"Unknown timer action {act}, sir."


def execute_system_info_tool(topic: str = "all") -> str:
    """Report current time/date, battery charge, and active window."""
    t = (topic or "all").lower().strip()
    bits: list[str] = []
    if t in ("all", "time", "date"):
        bits.append(f"It's {time.strftime('%I:%M %p').lstrip('0')} on {time.strftime('%A, %B %d')}")
    if t in ("all", "battery", "power"):
        try:
            import psutil
            bat = psutil.sensors_battery()
            if bat is not None:
                plug = "plugged in" if bat.power_plugged else "on battery"
                bits.append(f"battery is at {int(round(bat.percent))} percent and {plug}")
        except Exception:
            pass
    if t in ("all", "window", "active"):
        tw = get_target_window()
        if tw:
            bits.append(f"active window is {tw['title'][:50]}")
    return (", ".join(bits) + ", sir.") if bits else "System status looks normal, sir."


# ----------------------------------------------------------------------------
# Diagnostics: python tools.py --diag spotify|youtube
# ----------------------------------------------------------------------------
def _diag(site: str):
    print(f"UIA available: {HAS_UIA}")
    for i, w in enumerate(brave_windows()):
        print(f"[window {i}] active url: {omnibox_url(w)!r}")
        print(f"   tabs: {[ctrl_name(t)[:40] for t in tab_items(w)][:15]}")
    w = locate_site_window(site)
    print(f"{site} window found: {w is not None}")
    if w is not None:
        cands = spotify_candidates(w) if site == "spotify" else youtube_candidates(w)
        for i, c in enumerate(cands[:12]):
            print(f"  {i + 1}. {c['name'][:80]}  offscreen={c['offscreen']}")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--diag":
        _diag(sys.argv[2])
    else:
        print(__doc__)
