"""Comprehensive tests for v9 upgrades: Skydive computer-use, Gemini failover, VoiceEngine, tab telemetry, tiling, Antigravity/Gemini Neon, Dynamic Island, and War Room UI."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import types

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import brain
import computer_use
import main
import tools
import voice_engine
from core.mcp_bridge import default_mcp_server


class _Resp:
    def __init__(self, code: int, body: dict, headers: dict | None = None):
        self.status_code = code
        self._body = body
        self.headers = headers or {}
        self.text = json.dumps(body)

    def json(self):
        return self._body


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    brain.MODELS.__init__()
    brain.conversation_history.clear()
    computer_use.reset_cu_bans()
    monkeypatch.setattr(brain, "log_comms", lambda *a, **k: None)
    monkeypatch.setattr(computer_use, "log_comms", lambda *a, **k: None)
    monkeypatch.setattr(main, "log_comms", lambda *a, **k: None)
    monkeypatch.setattr(tools, "_log_comms_line", lambda *a, **k: None)
    main.STATE.update({
        "expanded": False,
        "hovering": False,
        "listening": False,
        "speaking": False,
        "mode": "STANDBY",
        "ghost": False,
        "opacity": 0.78,
        "war_opacity": 0.88,
        "pill_offset": [0, 0],
        "reply_text": "",
        "reply_hold_until": 0.0,
        "heard_text": "",
        "chat": [],
    })
    main.STATE["interrupt"].clear()
    main.LAST_SPOKEN.update(text="", end=0.0)
    yield
    main.STATE["interrupt"].clear()
    brain.conversation_history.clear()


# ----------------------------------------------------------------------------
# 1. Skydive computer_use tests
# ----------------------------------------------------------------------------
def test_cu_coordinates_exclusion_and_dedup():
    assert computer_use.denormalize_coord(0, 1920) == 0
    assert computer_use.denormalize_coord(999, 1920) == 1918
    assert computer_use.denormalize_point(500, 500, 1920, 1080) == (960, 540)

    ax, ay = computer_use.normalize_absolute(960, 540, 0, 0, 1920, 1080)
    assert 32000 <= ax <= 33500 and 32000 <= ay <= 33500

    rects = [(800, 0, 1120, 44)]
    assert computer_use.is_point_in_exclusion(960, 20, rects) is True
    assert computer_use.is_point_in_exclusion(500, 500, rects) is False

    prev = {"type": "click_at", "x": 500, "y": 500}
    assert computer_use.is_duplicate_click("click_at", 502, 501, prev) is True
    assert computer_use.is_duplicate_click("double_click", 502, 501, prev) is False
    assert computer_use.is_duplicate_click("click_at", 620, 500, prev) is False


def test_cu_safety_gates_adversarial():
    # Composite backout+risk label MUST still trigger confirmation
    ok, msg = computer_use.check_action_safety(
        {"type": "click_at", "x": 100, "y": 100},
        target_element={"name": "Cancel subscription and delete account", "type": "ButtonControl", "is_password": False},
    )
    assert ok is False and "delete" in msg.lower()

    # Pure backout UI label allowed
    ok_clean, _ = computer_use.check_action_safety(
        {"type": "click_at", "x": 100, "y": 100},
        target_element={"name": "Cancel", "type": "ButtonControl", "is_password": False},
    )
    assert ok_clean is True

    # Underscore risky label + password box (even unnamed!)
    ok_u, _ = computer_use.check_action_safety(
        {"type": "click_at", "x": 10, "y": 10},
        target_element={"name": "send_button", "type": "ButtonControl", "is_password": False},
    )
    assert ok_u is False

    ok_pw, msg_pw = computer_use.check_action_safety(
        {"type": "type_text", "text": "hunter2"},
        target_element={"name": "", "type": "EditControl", "is_password": True},
    )
    assert ok_pw is False and "password" in msg_pw.lower()

    # X11 key alias normalization + close combo blocking + obfuscated shell blocking
    ok_hk, _ = computer_use.check_action_safety({"type": "key_combination", "keys": "Control_L+Shift_L+Delete"})
    assert ok_hk is False

    ok_alt, _ = computer_use.check_action_safety({"type": "key_combination", "keys": "alt+f4"}, goal="type invoice")
    assert ok_alt is False

    ok_sh, _ = computer_use.check_action_safety({"type": "type_text", "text": "t^a^s^k^k^i^l^l /F /IM brave.exe"})
    assert ok_sh is False


def test_cu_parse_null_magnitude_and_mocked_loop(monkeypatch):
    payload = {
        "candidates": [{"content": {"parts": [
            {"thought": True, "text": "internal thought"},
            {"functionCall": {"name": "scroll_at", "args": {"x": 500, "y": 500, "direction": "down", "magnitude": None}}},
            {"functionCall": {"name": "triple_click", "args": {"x": 200, "y": 300}}},
        ]}}]
    }
    acts, _ = computer_use.parse_cu_actions(payload)
    assert len(acts) == 2 and acts[0]["type"] == "scroll_at" and acts[1]["type"] == "triple_click"

    # Mocked Skydive loop stops immediately on stop_event and respects CU_PRIMARY_MODEL quarantine
    ev = threading.Event()
    ev.set()
    monkeypatch.setattr(computer_use, "get_gemini_key", lambda: "AIza" + "x" * 25)
    res = computer_use.execute_skydive_task("open notepad", stop_event=ev)
    assert "stopped" in res.lower()

    monkeypatch.setattr(computer_use, "_is_aborted", lambda se=None: False)
    monkeypatch.setattr(tools, "capture_screen_b64", lambda max_width=1280: ("ZmFrZQ==", 1280, 720))
    monkeypatch.setattr(tools, "summarize_ui_context", lambda: "Desktop")
    monkeypatch.setattr(computer_use, "get_aero_exclusion_rects", lambda: [])
    called_urls = []

    def fake_post(url, **kw):
        called_urls.append(url)
        if computer_use.CU_PRIMARY_MODEL in url:
            return _Resp(404, {"error": {"message": "missing"}})
        return _Resp(200, {"candidates": [{"content": {"parts": [{"text": '{"actions":[{"type":"done","summary":"Arranged everything, sir."}]}'}]}}] })

    monkeypatch.setattr(computer_use.requests, "post", fake_post)
    out = computer_use.execute_skydive_task("arrange things", max_steps=2)
    assert "Arranged everything" in out
    assert not computer_use._cu_is_usable(computer_use.CU_PRIMARY_MODEL)


# ----------------------------------------------------------------------------
# 2. Brain upgrades: Gemini failover, vision skip-404, ui_click ordinal, sanitizer, STT
# ----------------------------------------------------------------------------
def test_brain_sanitizer_schema_gemini_and_stt(monkeypatch):
    dirty = "<think>hmm</think>Opening\u202fYouTube, sir.\n(Note: clicking the first link now.)"
    assert brain._sanitize_spoken_reply(dirty) == "Opening YouTube, sir."

    cleaned = brain._clean_gemini_schema({
        "type": "object",
        "additionalProperties": False,
        "properties": {"items": {"type": ["array", "null"], "default": []}, "q": {"type": "string", "title": "Q"}},
        "required": ["items", "nonexistent"],
    })
    assert "additionalProperties" not in cleaned
    assert cleaned["properties"]["items"]["type"] == "array"
    assert cleaned["properties"]["items"]["items"] == {"type": "string"}
    assert cleaned["required"] == ["items"]

    # STT 429 ban rotates whisper-large-v3-turbo -> whisper-large-v3
    monkeypatch.setattr(brain, "get_groq_key", lambda: "gsk_" + "x" * 30)
    monkeypatch.setattr(brain.requests, "get", lambda *a, **k: _Resp(200, {"data": [
        {"id": "whisper-large-v3-turbo", "active": True},
        {"id": "whisper-large-v3", "active": True},
    ]}))
    assert brain.stt_candidates()[0] == "whisper-large-v3-turbo"
    brain.report_stt_result("whisper-large-v3-turbo", 429, retry_after=30)
    assert brain.stt_candidates()[0] == "whisper-large-v3"


def test_brain_vision_gemini_skip404_and_ui_click_ordinal(monkeypatch):
    monkeypatch.setattr(brain, "get_groq_key", lambda: "gsk_" + "x" * 30)
    monkeypatch.setattr(brain, "get_gemini_key", lambda: "AIza" + "z" * 25)
    # Groq key lists ONLY text models (no vision model)
    monkeypatch.setattr(brain.requests, "get", lambda *a, **k: _Resp(200, {"data": [{"id": "qwen/qwen3.8-27b", "active": True}]}))
    posts = []

    def post(url, **kw):
        posts.append(url)
        return _Resp(200, {"candidates": [{"content": {"parts": [{"text": "You have Brave open, sir."}]}}]})

    monkeypatch.setattr(brain.requests, "post", post)
    ans = brain.vision_answer("what is on screen", "ZmFrZQ==", "Window: Brave", "gsk_" + "x" * 30)
    assert "Brave" in ans
    assert all("groq.com" not in u for u in posts) and any("generativelanguage.googleapis.com" in u for u in posts)

    # ui_click without text but with ordinal executes cleanly
    got = {}
    monkeypatch.setattr(brain, "execute_ui_click_tool", lambda txt, ord_, act: got.update(txt=txt, ord=ord_, act=act) or "Clicked Video 1, sir.")
    call = [{"id": "1", "type": "function", "function": {"name": "ui_click", "arguments": '{"action": "click", "ordinal": "first"}'}}]
    monkeypatch.setattr(brain.requests, "post", lambda *a, **k: _Resp(200, {"choices": [{"message": {"content": "", "tool_calls": call}}]}))
    out = brain.process_directive("click the first video on screen", lambda *a: None, lambda: None)
    assert "Clicked Video 1" in out and got == {"txt": "", "ord": "first", "act": "click"}


def test_brain_reset_generation_guard(monkeypatch):
    monkeypatch.setattr(brain, "get_groq_key", lambda: "gsk_" + "x" * 30)
    monkeypatch.setattr(brain.requests, "get", lambda *a, **k: _Resp(200, {"data": [{"id": "llama-3.3-70b-versatile"}]}))

    def slow_llm(messages, key):
        brain.reset_conversation()
        return {"content": "Stale reply", "tool_calls": [], "model": "llama-3.3-70b-versatile", "ms": 5, "error": ""}

    monkeypatch.setattr(brain, "llm_turn", slow_llm)
    brain.process_directive("hello", lambda *a: None, lambda: None)
    assert brain.conversation_history == []


# ----------------------------------------------------------------------------
# 3. VoiceEngine tests
# ----------------------------------------------------------------------------
def test_voice_engine_clauses_dsp_and_interrupt(monkeypatch):
    clauses = voice_engine._split_clauses("First sentence. Second clause! Final check?")
    assert len(clauses) >= 2

    dsp = voice_engine.UltronDspProcessor(22050)
    dry = np.sin(np.linspace(0, 20, 2205, dtype=np.float32)) * 0.4
    wet = dsp.process(dry)
    tail = dsp.flush_tail()
    assert len(wet) == int(round(len(dry) / dsp.pitch_factor)) and np.max(np.abs(wet)) <= 1.0
    assert len(tail) > 0

    assert voice_engine.set_persona("ultron") == "ultron"
    assert voice_engine.get_persona() == "ultron"
    assert voice_engine.set_persona("jarvis") == "jarvis"
    assert voice_engine.POWERSHELL_EXE.endswith(r"WindowsPowerShell\v1.0\powershell.exe")

    # Interrupt cancels fallback cleanly without deadlock
    ev = threading.Event()
    calls = []
    monkeypatch.setattr(voice_engine, "_speak_piper", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no model")))
    monkeypatch.setattr(voice_engine, "_speak_edge_tts", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    monkeypatch.setattr(voice_engine, "_speak_winrt", lambda *a, **k: calls.append("winrt") or True)
    assert voice_engine.speak_text("Systems online, sir.", interrupt_event=ev) is True
    assert calls == ["winrt"]


# ----------------------------------------------------------------------------
# 4. Tools & Bridges: Brave space path, URL dedup, host hijack, tiling, Antigravity, Gemini Neon
# ----------------------------------------------------------------------------
def test_tools_brave_path_url_dedup_host_and_tiling(monkeypatch):
    spawned = []
    monkeypatch.setattr(tools, "get_brave_path", lambda: r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe")
    monkeypatch.setattr(tools.os.path, "exists", lambda p: "brave.exe" in str(p))
    monkeypatch.setattr(tools.subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd) or types.SimpleNamespace(pid=1234))

    res = tools.launch_app("brave")
    assert "Opened brave" in res
    assert spawned and spawned[0] == [r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"]

    # _url_matches_host rejects spoofed google query params
    assert tools._url_matches_host("https://open.spotify.com/search/test", "spotify.com") is True
    assert tools._url_matches_host("https://www.google.com/search?q=spotify.com", "spotify.com") is False

    # launch_brave_new_tab deduplicates duplicate identical URLs within 2.5s, but dedup=False overrides
    spawned.clear()
    tools._last_tab_launch.update(url="", ts=0.0, ok=True)
    tools.launch_brave_new_tab("https://www.youtube.com/results?search_query=music")
    tools.launch_brave_new_tab("https://www.youtube.com/results?search_query=music")
    assert len(spawned) == 1
    tools.launch_brave_new_tab("https://www.youtube.com/results?search_query=music", dedup=False)
    assert len(spawned) == 2

    # Window tiling geometry across split / three_pane / tile / cascade
    r2 = tools._compute_window_rects(0, 0, 1920, 1040, "split", 2)
    assert r2 == [(0, 0, 960, 1040), (960, 0, 960, 1040)]
    r3 = tools._compute_window_rects(0, 0, 1920, 1040, "three_pane", 3)
    assert r3 == [(0, 0, 960, 1040), (960, 0, 960, 520), (960, 520, 960, 520)]
    r5 = tools._compute_window_rects(0, 0, 1920, 1040, "tile", 5)
    assert len(r5) == 5


def test_tools_antigravity_never_copilot_and_gemini_neon_safe_paste(monkeypatch):
    sent_ws = []
    monkeypatch.setattr(tools, "_send_vscode_ws", lambda payload, timeout=1.6: sent_ws.append(payload) or {"status": "success", "command": "antigravity.panel.focus"})
    monkeypatch.setattr(tools, "set_clipboard_text", lambda text: True)
    monkeypatch.setattr(tools, "_find_vscode_ide_windows", lambda: [])
    out = tools.execute_antigravity_tool("fix bug in main.py", self_heal=True)
    assert "Antigravity" in out
    assert sent_ws and sent_ws[0]["action"] == "trigger_antigravity"
    assert "copilot" not in json.dumps(sent_ws).lower()
    assert "workbench.action.chat" not in json.dumps(sent_ws).lower()

    # Gemini Neon refuses blind Ctrl+V + Enter if Brave tab URL isn't verified as gemini.google.com
    pressed = []
    monkeypatch.setattr(tools, "prepare_site", lambda site, url, navigate=False: (types.SimpleNamespace(NativeWindowHandle=1), "new"))
    monkeypatch.setattr(tools, "focus_hwnd", lambda h: True)
    monkeypatch.setattr(tools, "omnibox_url", lambda w: "https://www.google.com/")
    monkeypatch.setattr(tools, "press", lambda *k: pressed.append(k))
    monkeypatch.setattr(tools.time, "sleep", lambda s: None)
    g_out = tools.execute_gemini_neon_tool("help redesign UI")
    assert "clipboard" in g_out.lower() and pressed == []


def test_mcp_bridge_security_and_extension_parity():
    bad_read = default_mcp_server._tool_read_file("../../Windows/win.ini")
    assert "outside workspace" in bad_read.lower() or "denied" in bad_read.lower()
    bad_ps = default_mcp_server._tool_execute_powershell("Remove-Item -Recurse C:\\Temp")
    assert "blocked" in bad_ps.lower()

    repo_ext = open(os.path.join(os.path.dirname(tools.__file__), "extensions", "aero-bridge", "extension.js"), encoding="utf-8").read()
    assert "127.0.0.1" in repo_ext
    assert "workbench.action.chat.open" not in repo_ext
    assert "antigravity.panel.focus" in repo_ext


# ----------------------------------------------------------------------------
# 5. Main & UI regressions: SMTC 4 vs 5, voice collapse priority, move_island, ghost, speak_sync
# ----------------------------------------------------------------------------
def test_main_smtc_voice_collapse_ghost_and_move_island(monkeypatch):
    # Voice "back to island" / "island mode" collapses instead of expanding
    calls = []
    monkeypatch.setattr(main, "apply_win32_geometry", lambda expand=False, **k: calls.append(expand))
    monkeypatch.setattr(main, "speak_sync", lambda *a, **k: None)
    monkeypatch.setattr(main, "push_ui", lambda: None)

    main.execute_turn("back to island")
    assert calls[-1] is False
    main.execute_turn("island mode")
    assert calls[-1] is False
    main.execute_turn("expand war room")
    assert calls[-1] is True

    # move_island no longer raises NameError when listening=True and scales by DPI
    monkeypatch.setattr(main, "find_process_hwnd", lambda: 0)
    main.STATE["listening"] = True
    main.AeroJsApi().move_island(25, 10)
    assert main.STATE["pill_offset"][0] >= 25

    # Ghost mode clears lingering hover and respects debounce
    monkeypatch.setattr(main, "play_ui_chime", lambda *a, **k: None)
    main.STATE["hovering"] = True
    main._last_ghost_toggle = 0.0
    main.set_ghost_mode(True)
    assert main.STATE["ghost"] is True and main.STATE["hovering"] is False

    # Interrupted speak_sync before start must NOT poison LAST_SPOKEN
    main.STATE["interrupt"].set()
    main.LAST_SPOKEN.update(text="previous", end=10.0)
    main.speak_sync("should be skipped", priority=False)
    assert main.LAST_SPOKEN["text"] == "previous"

    # SMTC Playing status == 4, Paused == 5 (regression check in main.py)
    main_src = open(os.path.join(main.BASE_DIR, "main.py"), encoding="utf-8").read()
    assert "playing = (status_num == 4)" in main_src


# ----------------------------------------------------------------------------
# 6. v9.1 Live-Test Fix Regressions: Tab Reuse, Self-Heal, SMTC Colors, Mic/VAD/STT
# ----------------------------------------------------------------------------
def test_v91_browser_ctrl_l_and_search_tab_reuse(monkeypatch):
    # navigate_verified_tab falls back safely to Ctrl+L when omnibox UIA control is absent
    pressed, clipboard = [], []
    fake_win = types.SimpleNamespace(NativeWindowHandle=4242, Name="YouTube - Brave")
    monkeypatch.setattr(tools, "omnibox", lambda w: None)
    monkeypatch.setattr(tools, "_window_matches_site", lambda w, h, hints: (True, "", "youtube"))
    monkeypatch.setattr(tools, "focus_hwnd", lambda hw: True)
    monkeypatch.setattr(tools, "user32", types.SimpleNamespace(GetForegroundWindow=lambda: 4242))
    monkeypatch.setattr(tools, "set_clipboard_text", lambda txt: clipboard.append(txt) or True)
    monkeypatch.setattr(tools, "press", lambda *k: pressed.append(k))
    monkeypatch.setattr(tools.time, "sleep", lambda s: None)

    assert tools.navigate_verified_tab(fake_win, "https://www.youtube.com/results?search_query=loki", site="youtube") is True
    assert ("ctrl", "l") in pressed and ("ctrl", "v") in pressed and ("enter",) in pressed
    assert clipboard[-1].endswith("search_query=loki")

    # Refuses blind navigation when active tab is NOT on the target site
    monkeypatch.setattr(tools, "_window_matches_site", lambda w, h, hints: (False, "", "github"))
    assert tools.navigate_verified_tab(fake_win, "https://open.spotify.com/search/test", site="spotify") is False

    # Spotify search_and_play reuses existing matching search tab WITHOUT calling prepare_site(navigate=True)
    sp_win = types.SimpleNamespace(NativeWindowHandle=777, Name="Search for ishq sufiyaana | Spotify - Brave")
    monkeypatch.setattr(tools, "locate_site_window", lambda s: sp_win)
    monkeypatch.setattr(tools, "prepare_site", lambda *a, **k: pytest.fail("must reuse active matching search tab"))
    monkeypatch.setattr(tools, "spotify_candidates", lambda w: [{"name": "Play Ishq Sufiyana (Male) by Vishal-Shekhar", "ctrl": object(), "offscreen": False}])
    monkeypatch.setattr(tools, "uia_activate", lambda c: "Invoke")
    monkeypatch.setattr(tools, "_page_title", lambda w: "Ishq Sufiyana (Male) \u2022 Vishal-Shekhar")
    monkeypatch.setattr(tools, "press", lambda *k: None)
    monkeypatch.setattr(tools, "focus_hwnd", lambda hw: True)
    out = tools.execute_spotify_tool("search_and_play", song_query="ishq sufiyaana")
    assert "Ishq Sufiyana" in out


def test_v91_self_heal_error_filter_and_antigravity_routing(monkeypatch, tmp_path):
    log_p = tmp_path / "comms.log"
    log_p.write_text(
        "[2026-12-20 05:57:43] [DEVANG]: test user query\n"
        "[2026-12-20 05:57:43] [AERO_ERR]: Connection refused\n"
        "[2026-12-20 23:04:26] [STT_ERR]: whisper-large-v3-turbo: Read timed out.\n"
        "[2026-12-20 23:07:10] [TAB_TRACE]: NAVIGATE_TAB | url=https://open.spotify.com ok=False reason=no_omnibox\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(tools, "COMMS_LOG_FILE", str(log_p))
    errs = tools._read_recent_aero_errors(max_lines=10)
    joined = "\n".join(errs)
    assert "Connection refused" not in joined
    assert "[STT_ERR]" in joined and "ok=False" in joined

    # execute_antigravity_tool submits in IDE when bridge confirms clipboard & chat focus
    monkeypatch.setattr(tools, "_find_vscode_ide_windows", lambda: [{"hwnd": 999, "title": "Aero - Antigravity"}])
    monkeypatch.setattr(tools, "focus_hwnd", lambda hw: True)
    monkeypatch.setattr(tools, "set_clipboard_text", lambda t: True)
    monkeypatch.setattr(
        tools, "_send_vscode_ws",
        lambda p, timeout=1.6: {"status": "success", "result": {"clipboardWritten": True, "focusedChat": True, "submittedInIde": False}},
    )
    monkeypatch.setattr(tools, "_focus_and_submit_antigravity_ide", lambda prompt, vs_wins=None: (True, True, "submitted"))
    res = tools.execute_antigravity_tool("add shortcut for aero", self_heal=False)
    assert "Submitted" in res
    assert "modify, upgrade, fix" in brain.SYSTEM_PROMPT.lower()


def test_v91_smtc_palette_preference_mic_agc_and_hallucinations(monkeypatch):
    # 1. Album art palette extraction & warm fallback
    import io
    from PIL import Image
    img = Image.new("RGB", (32, 32), (218, 56, 72))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data_uri, c1, c2 = main._extract_art_and_palette(buf.getvalue(), "Mera Yaar", "Javed Bashir")
    assert data_uri.startswith("data:image/jpeg;base64,")
    assert c1.startswith("#") and len(c1) == 7 and c2.startswith("#") and len(c2) == 7
    empty_uri, fc1, fc2 = main._extract_art_and_palette(b"", "Test Song", "Artist")
    assert empty_uri == "" and fc1.startswith("#") and fc2.startswith("#")

    # 2. SMTC prefers PLAYING (4) over PAUSED (5)
    async def _pick():
        def mk_sess(app, status, title):
            props = types.SimpleNamespace(title=title, artist="Artist", album_title="Album", thumbnail=None)
            return types.SimpleNamespace(
                source_app_user_model_id=app,
                get_playback_info=lambda: types.SimpleNamespace(playback_status=status),
                try_get_media_properties_async=lambda p=props: asyncio.sleep(0, result=p),
            )
        s_paused = mk_sess("Spotify.exe", 5, "Paused Track")
        s_playing = mk_sess("Brave", 4, "Live Track")
        mgr = types.SimpleNamespace(get_current_session=lambda: s_paused, get_sessions=lambda: [s_paused, s_playing])
        return await main._pick_best_smtc_session(mgr)

    picked = asyncio.run(_pick())
    assert picked is not None and picked[3] == 4 and picked[2].title == "Live Track"

    # 3. Mic device selector avoids Bluetooth Hands-Free SCO when Intel Array is available
    monkeypatch.setattr(main, "list_input_devices", lambda pa=None: [
        {"index": 1, "name": "Headset (Poly VFree 60 Series)", "host_api": "MME", "channels": 1, "rate": 44100.0, "is_default": True, "supported_16k": True, "score": -49},
        {"index": 9, "name": "Microphone Array (Intel Smart Sound Technology)", "host_api": "Windows DirectSound", "channels": 4, "rate": 44100.0, "is_default": False, "supported_16k": True, "score": 147},
    ])
    idx, info = main._select_input_device(pa=object())
    assert idx == 9 and "Intel" in info["name"]

    # 4. _condition_pcm rejects quiet murmurs and boosts soft speech
    import array, math
    def _tone(amp, n=2400):
        return array.array("h", [int(amp * math.sin(i * 0.35)) for i in range(n)]).tobytes()
    assert main._condition_pcm(_tone(110)) is None
    boosted = main._condition_pcm(_tone(1000))
    assert boosted is not None
    arr = array.array("h")
    arr.frombytes(boosted)
    assert max(abs(x) for x in arr) >= 7500

    # 5. Icelandic/non-ASCII and soft hallucinations dropped; accented Latin words & real speech kept
    assert main.is_hallucination("Er \u00fea\u00f0 var f\u00e6dd?") is True
    assert main.is_hallucination("Play Beyonc\u00e9 Halo") is False
    assert main.is_hallucination("Amen.", [{"no_speech_prob": 0.45, "avg_logprob": -0.4}]) is True
    assert main.is_hallucination("Good morning", [{"no_speech_prob": 0.05, "avg_logprob": -0.18}]) is False


# ----------------------------------------------------------------------------
# 7. v9.2 Upgrades: Miss Minutes, Humanized Speech, Freefall RT & Galaxy UI
# ----------------------------------------------------------------------------
def test_v92_miss_minutes_voice_and_humanizer(monkeypatch):
    # Default persona & aliases normalize to miss_minutes
    assert voice_engine.DEFAULT_PERSONA == "miss_minutes"
    assert voice_engine._normalize_persona("Miss Minutes") == "miss_minutes"
    assert voice_engine._normalize_persona("loki") == "miss_minutes"
    assert voice_engine.set_persona("miss_minutes") == "miss_minutes"

    # MissMinutesDspProcessor shape & normalization bounds
    mm_dsp = voice_engine.MissMinutesDspProcessor(22050)
    dry = np.sin(np.linspace(0, 20, 2205, dtype=np.float32)) * 0.4
    wet = mm_dsp.process(dry)
    assert len(wet) == int(round(len(dry) / mm_dsp.pitch_factor)) and np.max(np.abs(wet)) <= 1.0

    # Human spoken normalizer removes raw paths, URLs, hotkeys, and snake_case noise
    spoken = voice_engine.humanize_for_speech(
        r"Opened https://chatgpt.com/c/12345 and C:\Users\devan\Desktop\Aero\main.py -> Press Ctrl+Alt+T (v9.2, 42ms, 88%)"
    )
    assert "https://" not in spoken and "12345" not in spoken and "\\" not in spoken
    assert "chatgpt dot com" in spoken
    assert "main dot py" in spoken
    assert "Control Alt T" in spoken
    assert "version 9 point 2" in spoken
    assert "42 milliseconds" in spoken and "88 percent" in spoken


def test_v92_freefall_rt_ring_early_stt_and_streaming(monkeypatch):
    import freefall_rt
    from PIL import Image

    # 1. ChangeGate + FrameRing change detection & non-blocking wait
    gate = freefall_rt.ChangeGate(threshold=1.5, heartbeat_s=5.0)
    img1 = Image.new("RGB", (128, 72), (10, 20, 40))
    img2 = Image.new("RGB", (128, 72), (10, 21, 40))  # sub-threshold jitter
    img3 = Image.new("RGB", (128, 72), (240, 120, 40))
    keep1, chg1, _ = gate.check(img1, 1.0)
    keep2, chg2, _ = gate.check(img2, 1.5)
    keep3, chg3, _ = gate.check(img3, 2.0)
    assert keep1 and chg1
    assert not keep2 and not chg2
    assert keep3 and chg3

    ring = freefall_rt.FrameRing(maxlen=4)
    f = freefall_rt.LiveFrame(b"jpg", "ZmFrZQ==", 128, 72, 1920, 1080, time.monotonic(), 0, True)
    pushed = ring.push(f)
    assert pushed.seq == 1 and ring.newest().b64 == "ZmFrZQ=="

    # 2. EarlyTranscriber starts speculative STT on pause, discards if user keeps talking, keeps when silent
    calls = []
    early = freefall_rt.EarlyTranscriber(lambda pcm, rate: calls.append(len(pcm)) or "open gpt", rate=16000, pause_ms=120)
    voice_f = b"\x20\x10" * 480  # 30ms voiced frame
    quiet_f = b"\x00\x00" * 480  # 30ms silence frame
    buf = bytearray()
    for _ in range(18):  # 540ms speech
        buf.extend(voice_f)
        early.feed(voice_f, True, lambda b=buf: bytes(b))
    for _ in range(5):   # 150ms pause >= 120ms triggers early STT
        buf.extend(quiet_f)
        early.feed(quiet_f, False, lambda b=buf: bytes(b))
    assert early.started_count == 1
    assert early.take(wait_s=1.0) == "open gpt"
    assert early.used_count == 1 and calls

    # Resume speaking invalidates prior early transcript cleanly
    early.reset()
    buf2 = bytearray()
    for _ in range(18):
        buf2.extend(voice_f)
        early.feed(voice_f, True, lambda b=buf2: bytes(b))
    for _ in range(5):
        buf2.extend(quiet_f)
        early.feed(quiet_f, False, lambda b=buf2: bytes(b))
    buf2.extend(voice_f)
    early.feed(voice_f, True, lambda b=buf2: bytes(b))
    assert early.take(wait_s=0.2) is None and early.discarded_count >= 1

    # 3. StreamingSpeechPipeliner emits clauses cleanly as tokens stream in
    emitted = []
    pipe = freefall_rt.StreamingSpeechPipeliner(emitted.append)
    for tok in ["Hey there! ", "I opened that up", " right now."]:
        pipe.feed(tok)
    pipe.flush()
    assert len(emitted) == 2 and "Hey there!" in emitted[0]


def test_v92_groq_skydive_fallback_and_audit_fixes(monkeypatch):
    # 1. Skydive works with GROQ_API_KEY alone (no Gemini key required!)
    monkeypatch.setattr(computer_use, "get_gemini_key", lambda: "")
    monkeypatch.setattr(computer_use, "get_groq_key", lambda: "gsk_" + "x" * 30)
    monkeypatch.setattr(tools, "capture_screen_b64", lambda max_width=1280: ("ZmFrZQ==", 1280, 720))
    monkeypatch.setattr(tools, "summarize_ui_context", lambda limit=25: "Active window: Browser")
    monkeypatch.setattr(tools, "collect_ui_elements", lambda max_items=60: ({"hwnd": 1}, []))
    monkeypatch.setattr(tools, "list_top_windows", lambda: [])
    monkeypatch.setattr(computer_use, "get_aero_exclusion_rects", lambda: [])
    monkeypatch.setattr(brain, "_pick_vision_models", lambda key: ["meta-llama/llama-4-scout-17b-16e-instruct"])
    seen_cu_urls = []
    monkeypatch.setattr(
        computer_use.requests,
        "post",
        lambda url, **kw: seen_cu_urls.append(url) or _Resp(200, {"choices": [{"message": {"content": '{"actions":[{"type":"done","summary":"All done via Groq vision."}]}'}}]}),
    )
    out = computer_use.execute_skydive_task("type hello", max_steps=1)
    assert "All done via Groq vision" in out
    assert seen_cu_urls and "api.groq.com" in seen_cu_urls[0]

    # 2. Reviewer audit fixes: multi-state listening+media pill width, _is_safe_antigravity_focus fail-closed, Galaxy UI selectors
    k = main.get_dpi_scale()
    _, _, w_lm, h_lm, _ = main._target_rect(expand=False, hover=False, has_media=True, listening=True, has_toast=False)
    assert w_lm >= int(380 * k) and h_lm == int(38 * k)

    # _is_safe_antigravity_focus rejects unknown/Explorer TreeItem focus
    fake_tree = types.SimpleNamespace(ControlTypeName="TreeItemControl", ClassName="", AutomationId="", Name="main.py")
    monkeypatch.setattr(tools, "HAS_UIA", True)
    monkeypatch.setattr(tools, "auto", types.SimpleNamespace(GetFocusedControl=lambda: fake_tree))
    assert tools._is_safe_antigravity_focus() is False

    ui_src = open(os.path.join(main.BASE_DIR, "ui.html"), encoding="utf-8").read()
    for tok in ('data-persona="miss_minutes"', 'toggleMicMenu', 'id="mic-menu"', "// GALAXY CORE"):
        assert tok in ui_src


def test_v92_final_audit_regressions(monkeypatch):
    import threading
    import time
    import freefall_rt

    # 1. humanize_for_speech: underscores, hotkeys, spaced Windows paths, URL punctuation, schemeless URLs, idempotency
    h1 = voice_engine.humanize_for_speech("Check https://openai.com/docs. Run foo_bar_baz with Alt+F4 or Esc.")
    assert "openai dot com." in h1
    assert "foo bar baz" in h1
    assert "Alt F4 or Esc" in h1
    h2 = voice_engine.humanize_for_speech(r"Opened C:\Program Files (x86)\Aero\my_app.exe. Visit github.com/notASIMO/Aero.")
    assert "my app dot exe." in h2
    assert "github dot com." in h2
    assert voice_engine.humanize_for_speech(h1) == h1

    # 2. EarlyTranscriber non-blocking take(wait_s=0.0) & StreamingSpeechPipeliner decimals / commas
    gate = threading.Event()
    def _slow_stt(pcm, rate):
        gate.wait(0.25)
        return "ready now"
    et = freefall_rt.EarlyTranscriber(_slow_stt, rate=16000, pause_ms=60)
    et._start_worker(b"\x01\x00" * 16000)
    t0 = time.monotonic()
    assert et.take(wait_s=0.0) is None
    assert (time.monotonic() - t0) < 0.08
    gate.set()
    assert et.take(wait_s=0.8) == "ready now"

    chunks = []
    p = freefall_rt.StreamingSpeechPipeliner(chunks.append, min_chars=18)
    for tok in ["Hi, ", "Aero 9.2 is live now, ", "and ready to help you."]:
        p.feed(tok)
    p.flush()
    assert chunks == ["Hi, Aero 9.2 is live now,", "and ready to help you."]

    # 3. Bare 'island' does not hijack 'play island in the sun'
    routed = []
    monkeypatch.setattr(main, "process_directive", lambda h, *a, **k: routed.append(h) or "Playing it.")
    monkeypatch.setattr(main, "speak_sync", lambda *a, **k: None)
    main.execute_turn("play island in the sun", source="voice")
    assert routed == ["play island in the sun"]

    # 4. _is_safe_antigravity_focus fails closed when UIA unavailable
    monkeypatch.setattr(tools, "HAS_UIA", False)
    assert tools._is_safe_antigravity_focus() is False

    # 5. Gemini 429 in _request_cu_step fails over to Groq vision
    monkeypatch.setattr(brain, "_pick_vision_models", lambda k: ["meta-llama/llama-4-scout-17b-16e-instruct"])
    seen = []
    def _fake_post(url, **kw):
        seen.append(url)
        if "generativelanguage.googleapis.com" in url:
            return _Resp(429, {"error": {"message": "quota exceeded"}})
        return _Resp(200, {"choices": [{"message": {"content": '{"actions":[{"type":"done","summary":"Failover OK."}]}'}}]})
    monkeypatch.setattr(computer_use.requests, "post", _fake_post)
    acts, summary, err = computer_use._request_cu_step("test", "ZmFrZQ==", gemini_key="AIza" + "y" * 24, groq_key="gsk_" + "x" * 24)
    assert not err and summary == "Failover OK." and any("api.groq.com" in u for u in seen)

    # 6. _consume_groq_sse strips split <think> blocks from stream_cb
    lines = [
        'data: {"choices":[{"delta":{"content":"<thi"}}]}',
        'data: {"choices":[{"delta":{"content":"nk>secret"}}]}',
        'data: {"choices":[{"delta":{"content":"</think>Hello"}}]}',
        'data: {"choices":[{"delta":{"content":" there!"}}]}',
        "data: [DONE]",
    ]
    streamed = []
    fake_sse = types.SimpleNamespace(iter_lines=lambda decode_unicode=True: iter(lines))
    raw_txt, t_calls = brain._consume_groq_sse(fake_sse, stream_cb=streamed.append)
    assert "".join(streamed) == "Hello there!" and t_calls == []

    # 7. MCP PowerShell guard catches backtick obfuscation
    from core.mcp_bridge import MCPServer
    srv = MCPServer()
    assert "blocked" in srv._tool_execute_powershell("r`m -rf C:\\temp").lower()
    assert "blocked" in srv._tool_execute_powershell("I`EX (New-Object Net.WebClient)").lower()

    # 8. CSWSH origin guard & terminal wildcard removal in aero-bridge; GLSL/mic-menu fixes in ui.html
    bridge_ts = open(os.path.join(main.BASE_DIR, "aero-bridge", "src", "extension.ts"), encoding="utf-8").read()
    assert "req.headers.origin !== undefined" in bridge_ts
    assert "'workbench.action.terminal.'" not in bridge_ts
    ui_html = open(os.path.join(main.BASE_DIR, "ui.html"), encoding="utf-8").read()
    assert "pow((dr-" not in ui_html
    assert "\u00a4" not in ui_html and "currentMedia&&currentMedia.active&&currentMedia.playing" in ui_html
    assert "replace(/</g,'&lt;')" in ui_html
    assert "return pywebview.api[f](...a)" in ui_html
    assert 'data-theme="astral"' in ui_html
    for tok in ("setGalaxyTheme", "toggleChatHeight", "toggleSwarmDrawer", "open_antigravity", "hud-clock"):
        assert tok in ui_html
    # Mic menu sits directly under #war outside .hud-shell/.top backdrop-filter containing block
    assert ui_html.index('<div class="hud-shell">') < ui_html.index('<div class="mic-menu" id="mic-menu"')


def test_v93_audio_routing_and_open_choice_prompt(monkeypatch):
    import numpy as np

    # 1. Native 48kHz 2ch downmix & resample to 16kHz 1ch (480 samples = 960 bytes)
    raw_48k_2ch = np.full((1440, 2), 1200, dtype=np.int16).tobytes()
    out_16k = main._to_16k_mono_pcm(raw_48k_2ch, 48000, 2)
    assert len(out_16k) == 960
    assert main.frame_rms(out_16k) > 1000.0

    # 2. Muted default Bluetooth Headset is skipped in favor of unmuted Realtek Speaker
    monkeypatch.setenv("AERO_SPEAKER_DEVICE", "")
    monkeypatch.setattr(voice_engine, "_list_win_render_endpoints", lambda force=False: [
        {"name": "Headset (Poly VFree 60 Series Hands-Free)", "default": True, "vol": 0.79, "mute": True},
        {"name": "Headphones (Poly VFree 60 Series)", "default": False, "vol": 0.0, "mute": True},
        {"name": "Speaker (Realtek(R) Audio)", "default": False, "vol": 0.54, "mute": False},
    ])
    fake_devs = [
        {"name": "Headset (Poly VFree 60 Series H", "hostapi": 0, "max_output_channels": 8, "default_samplerate": 44100.0},
        {"name": "Speaker (Realtek(R) Audio)", "hostapi": 0, "max_output_channels": 2, "default_samplerate": 44100.0},
    ]
    fake_sd = types.SimpleNamespace(
        query_devices=lambda: fake_devs,
        query_hostapis=lambda hi: {"name": "MME"},
        check_output_settings=lambda **kw: None,
    )
    out_idx, out_sr, out_ch = voice_engine._pick_target_output_device(fake_sd, 22050, 1)
    assert out_idx == 1 and out_sr == 22050 and out_ch == 1

    # Output PCM adaptation 22050Hz 1ch -> 48000Hz 2ch
    mono_arr = np.full((2205, 1), 1000, dtype=np.int16)
    adapted = voice_engine._adapt_output_pcm(mono_arr, 22050, 48000, 2)
    assert adapted.shape == (4800, 2)

    # 3. transcribe() uses local session (no NoneType _http crash) & hits offline whisper on Groq 429
    monkeypatch.setattr(main, "_http", None)
    monkeypatch.setattr(main, "get_groq_key", lambda: "gsk_" + "x" * 24)
    monkeypatch.setattr(main, "get_gemini_key", lambda: "")
    monkeypatch.setattr(main, "pick_stt_model", lambda: "whisper-large-v3-turbo")
    monkeypatch.setattr(main, "stt_candidates", lambda k: [])
    class _Sess429:
        def post(self, *a, **k):
            return _Resp(429, {"error": {"message": "rate limit"}}, {"retry-after": "5"})
    monkeypatch.setattr(main, "_get_http_session", lambda: _Sess429())
    monkeypatch.setattr(main, "_transcribe_local_whisper", lambda p, r: "open brave offline")
    assert main.transcribe(b"\x01\x00" * 8000, 16000) == "open brave offline"

    # 4. Open existing tab/window check prompts user first, then executes choice cleanly
    brain.reset_conversation()
    monkeypatch.setattr(brain, "get_groq_key", lambda: "gsk_" + "x" * 24)
    monkeypatch.setattr(brain, "get_gemini_key", lambda: "")
    monkeypatch.setattr(brain, "find_existing_open_target", lambda k, t: {
        "kind": k, "target": t, "hwnd": 999, "title": "Home - YouTube", "tab_name": "Home - YouTube", "other_desktop": True, "label": "youtube.com"
    })
    activated = []
    fresh_launched = []
    monkeypatch.setattr(brain, "activate_existing_open_target", lambda m: activated.append(m["hwnd"]) or "Switched to your open tab (Home - YouTube).")
    monkeypatch.setattr(brain, "_run_fresh_open", lambda n, a: fresh_launched.append((n, a)) or "Opened a fresh tab.")
    monkeypatch.setattr(brain, "llm_turn", lambda msgs, key, stream_cb=None: {
        "content": "", "tool_calls": [{"function": {"name": "web_action", "arguments": '{"action":"open_url","query":"https://www.youtube.com"}'}}],
        "model": "llama-3.3-70b-versatile", "ms": 20, "error": "",
    })
    ask_reply = brain.process_directive("open youtube", lambda *a: None, lambda: None)
    assert "already open" in ask_reply.lower() and "fresh" in ask_reply.lower()
    assert not activated and not fresh_launched

    # Follow-up "switch to that tab" switches directly without hitting LLM again
    monkeypatch.setattr(brain, "llm_turn", lambda *a, **k: pytest.fail("Should resolve pending open choice directly"))
    switch_reply = brain.process_directive("switch to that one", lambda *a: None, lambda: None)
    assert activated == [999] and "switched" in switch_reply.lower()

    # Fresh choice round-trip
    monkeypatch.setattr(brain, "llm_turn", lambda msgs, key, stream_cb=None: {
        "content": "", "tool_calls": [{"function": {"name": "app_control", "arguments": '{"action":"launch","target":"Brave"}'}}],
        "model": "llama-3.3-70b-versatile", "ms": 20, "error": "",
    })
    ask_app = brain.process_directive("open brave", lambda *a: None, lambda: None)
    assert "already open" in ask_app.lower()
    fresh_reply = brain.process_directive("open a fresh one", lambda *a: None, lambda: None)
    assert fresh_launched == [("app_control", {"action": "launch", "target": "Brave"})] and "fresh" in fresh_reply.lower()
    brain.reset_conversation()


def test_v94_mic_silence_guard_stt_filter_and_gemini_safe(monkeypatch):
    import array

    # 1. Working mic that already saw audio NEVER gets blacklisted during long quiet pauses
    monkeypatch.setattr(main, "_BAD_MIC_COOLDOWN", {})
    silent_frame = b"\x00\x00" * 480
    loud_frame = array.array("h", [1200] * 480).tobytes()
    frames = [silent_frame] * 12 + [loud_frame] * 3 + [silent_frame] * 320

    class _EOFStream:
        def __init__(self, f):
            self._it = iter(f)

        def read(self, n, exception_on_overflow=False):
            try:
                return next(self._it)
            except StopIteration:
                raise EOFError

    eng = main.VoiceEngine(lambda *_: None, lambda: False, lambda: None, lambda *_: None)
    try:
        eng._loop(_EOFStream(frames), stream_rate=16000, stream_ch=1, dev_idx=18, dev_info={"score": 180})
    except EOFError:
        pass
    assert 18 not in main._BAD_MIC_COOLDOWN
    assert not eng._reopen.is_set()

    # 2. Gemini empty/no-content candidate does NOT crash transcribe() with KeyError 'content'
    with monkeypatch.context() as mp:
        mp.setattr(main, "_GEM_STT_COOLDOWN", {})
        mp.setattr(main, "get_groq_key", lambda: "")
        mp.setattr(main, "get_gemini_key", lambda: "AIza" + "k" * 24)

        class _GemNoContent:
            def post(self, *a, **k):
                return _Resp(200, {"candidates": [{"finishReason": "NO_CONTENT"}]})

        mp.setattr(main, "_get_http_session", lambda: _GemNoContent())
        mp.setattr(main, "_transcribe_local_whisper", lambda p, r: None)
        assert main.transcribe(b"\x01\x00" * 8000, 16000) is None

    # 3. Repetition loop + soft hallucination filtering catches Whisper phantoms
    assert main.is_hallucination("Do you want me to be your girlfriend?  No, no.  No.  No!  No, no!  No, no!") is True
    assert main.is_hallucination("I'm sorry.", [{"no_speech_prob": 0.42, "avg_logprob": -0.35}]) is True
    assert main.is_hallucination("Open Brave now", [{"no_speech_prob": 0.02, "avg_logprob": -0.15}]) is False

    # 4. _transcribe_local_whisper filters segments internally with vad_filter=True + is_hallucination
    class _FakeSeg:
        def __init__(self, text, nsp=0.75, lp=-0.9):
            self.text = text
            self.no_speech_prob = nsp
            self.avg_logprob = lp
            self.compression_ratio = 1.2

    called_kw = {}

    class _FakeWhisper:
        def transcribe(self, audio, **kw):
            called_kw.update(kw)
            return ([_FakeSeg("I'm sorry.", nsp=0.55, lp=-0.70)], None)

    monkeypatch.setattr(main, "_LOCAL_WHISPER_MODEL", _FakeWhisper())
    monkeypatch.setattr(main, "_LOCAL_WHISPER_FAILED", False)
    assert main._transcribe_local_whisper(loud_frame * 8, 16000) is None
    assert called_kw.get("vad_filter") is True and called_kw.get("condition_on_previous_text") is False

    # 5. Edge mixer endpoint selection resolves unmuted Realtek Speaker over muted Headset
    monkeypatch.setattr(voice_engine, "_list_win_render_endpoints", lambda force=False: [
        {"name": "Headset (Poly VFree 60 Series Hands-Free)", "default": True, "vol": 0.80, "mute": True},
        {"name": "Speaker (Realtek(R) Audio)", "default": False, "vol": 0.60, "mute": False},
    ])
    pref_name, reason = voice_engine._pick_preferred_output_name()
    assert "Speaker (Realtek(R) Audio)" in pref_name and "muted=True" in reason


def test_v95_dual_war_room_layouts_and_opacity():
    # Default war_opacity in main.py STATE definition boosted to 0.98 for crisp deep-space contrast
    main_src = open(main.__file__, encoding="utf-8").read()
    assert '"war_opacity": 0.98' in main_src
    ui_html = open(os.path.join(main.BASE_DIR, "ui.html"), encoding="utf-8").read()
    for tok in ('data-layout="cockpit"', 'data-layout="cosmos"', "setLayoutMode", "aero_war_layout"):
        assert tok in ui_html
    assert "pow(max(0." not in ui_html
