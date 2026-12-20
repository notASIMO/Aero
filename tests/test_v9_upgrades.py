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
