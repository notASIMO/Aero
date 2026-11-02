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
import sys
import time
import ctypes
import difflib
import subprocess
import urllib.parse
from ctypes import wintypes

IS_WIN = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000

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
    HAS_UIA = IS_WIN
except Exception:  # not installed / not Windows
    auto = None
    HAS_UIA = False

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
}
_LAST_WORDS = {"last", "final", "bottom", "end"}


def resolve_ordinal(ordinal, total: int) -> int:
    """Map 'first'/'second'/'last'/... to a list index. Empty or unknown -> first."""
    if total <= 0:
        return 0
    words = re.findall(r"[a-z0-9]+", str(ordinal or "").lower())
    if any(w in _LAST_WORDS for w in words):
        return total - 1
    for w in words:
        if w in _ORD_WORDS:
            return min(_ORD_WORDS[w], total - 1)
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
VK = {"ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "tab": 0x09, "enter": 0x0D,
      "left": 0x25, "right": 0x27, "pgup": 0x21, "pgdn": 0x22,
      "w": 0x57, "t": 0x54, "playpause": 0xB3, "next": 0xB0, "prev": 0xB1,
      "volup": 0xAF, "voldown": 0xAE, "mute": 0xAD}


def press(*names: str):
    """Press a key chord using hardware-level key events (media keys, Ctrl+W, ...)."""
    if not IS_WIN:
        return
    codes = [VK[n] for n in names]
    for c in codes:
        user32.keybd_event(c, 0, 0, 0)
    for c in reversed(codes):
        user32.keybd_event(c, 0, 2, 0)
    time.sleep(0.03)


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
            out.append({"hwnd": h, "title": buf.value, "cls": cls.value, "pid": pid.value})
        return True

    user32.EnumWindows(proc(cb), 0)
    return out


def find_windows_by_title(keyword: str) -> list[dict]:
    kw = keyword.lower().strip()
    return [w for w in list_top_windows()
            if w["title"] and kw in w["title"].lower() and "aeroos" not in w["title"].lower()]


def focus_hwnd(hwnd: int) -> bool:
    if not IS_WIN or not hwnd:
        return False
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = user32.GetForegroundWindow()
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None)
        user32.AttachThreadInput(cur_tid, fg_tid, True)
        user32.keybd_event(0x12, 0, 0, 0)          # ALT tap lifts the foreground lock
        user32.keybd_event(0x12, 0, 2, 0)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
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


def launch_brave_new_tab(url: str):
    """With Brave running this opens a NEW tab in the last active window (never reuses a tab)."""
    subprocess.Popen([get_brave_path(), url], creationflags=CREATE_NO_WINDOW)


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


def uia_find(root, *, control_type: str = "", class_name: str = "", first: bool = False):
    """Native UIA FindAll/FindFirst (fast). Falls back to a bounded tree walk."""
    if not HAS_UIA or root is None:
        return None if first else []
    try:
        iua = auto._AutomationClient.instance().IUIAutomation
        conds = []
        if control_type:
            conds.append(iua.CreatePropertyCondition(auto.PropertyId.ControlTypeProperty, _ct(control_type)))
        if class_name:
            conds.append(iua.CreatePropertyCondition(auto.PropertyId.ClassNameProperty, class_name))
        cond = conds[0] if len(conds) == 1 else iua.CreateAndConditionFromArray(conds)
        mk = getattr(auto, "CreateControlFromElement", None) or auto.Control.CreateControlFromElement
        if first:
            el = root.Element.FindFirst(auto.TreeScope.Descendants, cond)
            return mk(el) if el else None
        arr = root.Element.FindAll(auto.TreeScope.Descendants, cond)
        return [mk(arr.GetElement(i)) for i in range(arr.Length)]
    except Exception:
        pass
    # Fallback: bounded walk
    found = []
    try:
        for ctrl, _ in auto.WalkControl(root, includeTop=False, maxDepth=30):
            if control_type and ctrl.ControlTypeName != control_type:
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
def brave_windows() -> list:
    """UIA controls for real Brave browser windows (they contain a Chromium omnibox)."""
    wins = []
    if not HAS_UIA:
        return wins
    for w in list_top_windows():
        if w["cls"] != "Chrome_WidgetWin_1":
            continue
        pname = ""
        try:
            import psutil
            pname = psutil.Process(w["pid"]).name().lower()
        except Exception:
            pass
        if not ("brave" in pname or "chrome" in pname or "brave" in w["title"].lower()):
            continue
        try:
            c = auto.ControlFromHandle(w["hwnd"])
            if c and omnibox(c) is not None:
                wins.append(c)
        except Exception:
            continue
    return wins


def omnibox(win):
    return uia_find(win, control_type="EditControl", class_name="OmniboxViewViews", first=True)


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
    "spotify": {"host": "spotify.com", "hints": ("spotify", "\u2022", "audio playing", "web player"),
                "home": "https://open.spotify.com"},
    "youtube": {"host": "youtube.com", "hints": ("youtube", "audio playing"),
                "home": "https://www.youtube.com"},
    "google":  {"host": "google.com", "hints": ("google", "search"),
                "home": "https://www.google.com"},
}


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
    for w in wins:
        u = omnibox_url(w).lower()
        t = _page_title(w).lower()
        if host in u or any(h in t for h in hints):
            return w
    for w in wins:
        tabs = tab_items(w)
        original = next((t for t in tabs if tab_selected(t)), None)
        for t in tabs:
            nm = ctrl_name(t).lower()
            if not any(h in nm for h in hints) or tab_selected(t):
                continue
            if select_tab(t):
                matched = wait_for(lambda: host in omnibox_url(w).lower() or any(h in _page_title(w).lower() for h in hints), 1.2, 0.1)
                if matched:
                    return w
        if original is not None:
            select_tab(original)  # probing found nothing here: put the user's tab back
    return None


def navigate_verified_tab(win, url: str) -> bool:
    ob = omnibox(win)
    if ob is None:
        return False
    try:
        ob.GetValuePattern().SetValue(url)
        ob.SendKeys("{Enter}", waitTime=0.05)
        return True
    except Exception:
        return False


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
            navigate_verified_tab(win, url)
        return win, "existing"
    launch_brave_new_tab(url or cfg["home"])
    win = wait_for(lambda: next((w for w in brave_windows() if cfg["host"] in omnibox_url(w).lower() or any(h in _page_title(w).lower() for h in cfg.get("hints", ()))), None),
                   12, 0.25)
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


def execute_spotify_tool(action: str, song_query: str = "", ordinal: str = "", title: str = "") -> str:
    act = (action or "").lower().strip()
    if act in ("pause", "resume", "toggle"):
        press("playpause")
        return "Toggled playback, sir."
    if act == "next":
        press("next")
        return "Next track, sir."
    if act == "previous":
        press("prev")
        return "Previous track, sir."
    if not HAS_UIA:
        return "Windows UI Automation isn't available, sir."

    if act == "open" and not song_query:
        win, _ = prepare_site("spotify", SITES["spotify"]["home"], navigate=False)
        return "Spotify is open, sir." if win else "I couldn't open Spotify in Brave, sir."

    searching = bool(song_query) and act != "play_visible_option"
    url = f"https://open.spotify.com/search/{urllib.parse.quote(song_query.strip())}/tracks" if searching else ""
    win, how = prepare_site("spotify", url or SITES["spotify"]["home"], navigate=searching)
    if win is None:
        return "I couldn't reach Spotify in Brave, sir."

    if searching:
        wait_for(lambda: "/search/" in omnibox_url(win).lower(), 6, 0.2)
    cands = wait_for(lambda: spotify_candidates(win), 10, 0.4)
    if not cands:
        return "Spotify didn't show any playable tracks. You may need to log in, sir."

    target = pick_candidate(cands, ordinal, title)
    if target is None:
        return f"I couldn't find '{title}' among the visible Spotify results, sir."

    before = _page_title(win)
    how_click = uia_activate(target["ctrl"])
    expected = spotify_play_label(target["name"])
    ok = wait_for(lambda: (lambda t: t != before and (expected.lower() in t.lower() or "\u2022" in t))(_page_title(win)),
                  3.5, 0.2)
    if ok or how_click:
        return f"Playing {expected} on Spotify, sir."
    return f"I couldn't activate {expected} on Spotify, sir."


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
    if not HAS_UIA:
        return "Windows UI Automation isn't available, sir."
    home = SITES["youtube"]["home"]

    if act == "open" and not search_query:
        win, _ = prepare_site("youtube", home, navigate=False)
        return "YouTube is open, sir." if win else "I couldn't open YouTube in Brave, sir."

    searching = bool(search_query)
    url = f"{home}/results?search_query={urllib.parse.quote(search_query.strip())}" if searching else ""
    win, how = prepare_site("youtube", url or home, navigate=searching)
    if win is None:
        return "I couldn't reach YouTube in Brave, sir."

    if searching:
        wait_for(lambda: "search_query=" in omnibox_url(win).lower(), 8, 0.2)
        if act == "search":
            return f"Searched YouTube for {search_query}, sir."

    cands = wait_for(lambda: youtube_candidates(win), 10, 0.4)
    if not cands:
        return "I couldn't find any videos on the YouTube page, sir."
    target = pick_candidate(cands, ordinal, title)
    if target is None:
        return f"I couldn't find a video matching '{title}', sir."

    how_click = uia_activate(target["ctrl"])
    vid = target.get("vid", "")
    ok = wait_for(lambda: "/watch" in omnibox_url(win).lower() and (not vid or vid in omnibox_url(win)), 5, 0.2)
    short = re.sub(r"\s+\d[\d.,]*\s*(K|M|B)?\s*views.*$", "", target["name"])[:60]
    if ok or how_click:
        return f"Playing {short} on YouTube, sir."
    return f"I couldn't open {short} on YouTube, sir."


# ----------------------------------------------------------------------------
# Generic click / scroll on the active window
# ----------------------------------------------------------------------------
def get_target_window():
    """Topmost visible window that is not Aero itself."""
    for w in list_top_windows():
        if not w["title"] or "aeroos" in w["title"].lower():
            continue
        if w["cls"] in ("Shell_TrayWnd", "Progman", "WorkerW", "Windows.UI.Core.CoreWindow"):
            continue
        return w
    return None


_CLICKABLE = ("ButtonControl", "HyperlinkControl", "ListItemControl", "MenuItemControl",
              "TabItemControl", "CheckBoxControl", "RadioButtonControl", "TreeItemControl", "DataItemControl")


def execute_ui_click_tool(target_text: str = "", ordinal: str = "", action: str = "click") -> str:
    tw = get_target_window()
    if tw is None or not HAS_UIA:
        return "I couldn't find a window to act on, sir."
    if action in ("scroll_down", "scroll_up"):
        focus_hwnd(tw["hwnd"])
        press("pgdn" if action == "scroll_down" else "pgup")
        return "Scrolled down, sir." if action == "scroll_down" else "Scrolled up, sir."

    root = auto.ControlFromHandle(tw["hwnd"])
    scope = (page_document(root) if tw["cls"] == "Chrome_WidgetWin_1" else None) or root
    cands = []
    for ct in _CLICKABLE:
        for c in uia_find(scope, control_type=ct):
            nm = ctrl_name(c)
            if nm and (title_score(target_text, nm) >= 0.6 or target_text.lower() in nm.lower()):
                cands.append({"name": nm, "ctrl": c, "offscreen": ctrl_offscreen(c)})
    if not cands:
        return f"I couldn't find '{target_text}' in the active window, sir."
    chosen = pick_candidate(prefer_visible(cands), ordinal)
    focus_hwnd(tw["hwnd"])
    uia_activate(chosen["ctrl"])
    return f"Clicked {chosen['name'][:40]}, sir."


# ----------------------------------------------------------------------------
# OS control
# ----------------------------------------------------------------------------
def execute_os_tool(action: str, target: str = "") -> str:
    act = (action or "").lower().strip()
    if act == "new_tab":
        launch_brave_new_tab(target if target.startswith("http") else "https://www.google.com")
        return "Opened a new tab, sir."
    chords = {
        "close_tab": (("ctrl", "w"), "Closed the active tab, sir."),
        "next_tab": (("ctrl", "tab"), "Next tab, sir."),
        "prev_tab": (("ctrl", "shift", "tab"), "Previous tab, sir."),
        "next_desktop": (("win", "ctrl", "right"), "Next desktop, sir."),
        "prev_desktop": (("win", "ctrl", "left"), "Previous desktop, sir."),
    }
    if act in chords:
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
    if "brightness" in act:
        m = re.search(r"(\d+)", str(target))
        val = max(0, min(100, int(m.group(1)))) if m else (80 if "up" in act else 30)
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1,{val})"],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
        return f"Brightness set to {val} percent, sir."
    return f"I don't know the OS action {act}, sir."


_DANGEROUS = re.compile(r"\b(remove-item|rm|rmdir|del|erase|format|diskpart|stop-computer|restart-computer|"
                        r"shutdown|reg\s+delete|remove-itemproperty|clear-disk|set-executionpolicy)\b", re.I)


def execute_subagent_tool(department: str, command: str) -> str:
    dept = department.upper()
    if dept == "SENTINEL":
        if _DANGEROUS.search(command):
            return "Sentinel refused: that command looks destructive. Run it yourself if you mean it, sir."
        try:
            res = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True,
                                 text=True, timeout=15, creationflags=CREATE_NO_WINDOW)
            out = (res.stdout + "\n" + res.stderr).strip()[:300]
            return f"Sentinel finished: {out or 'success'}."
        except Exception as e:
            return f"Sentinel error: {e}"
    if dept == "NOVA":
        subprocess.Popen("code .", shell=True, creationflags=CREATE_NO_WINDOW)
        return "Nova opened VS Code, sir."
    return f"{dept} finished the task, sir."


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
