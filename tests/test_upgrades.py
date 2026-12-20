"""Unit and integration tests for upgraded Aero capabilities (overlay, OS tools, vision, voice, Dynamic Island)."""
import asyncio
import json
import os
import time

import pytest

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import overlay
import tools
import brain
import main
from core.async_llm import AsyncStreamingLLM


@pytest.fixture(autouse=True)
def reset_globals(monkeypatch):
    brain.MODELS.__init__()
    brain.conversation_history.clear()
    monkeypatch.setattr(brain, "log_comms", lambda *a, **k: None)
    monkeypatch.setattr(main, "log_comms", lambda *a, **k: None)
    yield
    brain.conversation_history.clear()
    main.LAST_SPOKEN.update(text="", end=0.0)


# ----------------------------------------------------------------------------
# overlay.py geometry & safe dispatch
# ----------------------------------------------------------------------------
def test_overlay_normalize_and_geometry():
    assert overlay.normalize_rect([-10, -5, 2500, 1200], 1920, 1080) == (0, 0, 1920, 1080)
    assert overlay.normalize_rect([100, 100, 90, 200], 1920, 1080) is None
    assert overlay.normalize_rect([10, 20], 1920, 1080) is None

    start, end = overlay.compute_beam_endpoints((100, 300, 220, 340), 1920, pill_y=46)
    assert start == (960, 46)
    assert end == (160, 300)

    # Normal target near top-middle -> card appears below target
    cx, cy, cw, ch = overlay.compute_card_rect((200, 200, 320, 240), 1920, 1080)
    assert cy >= 240
    assert cy + ch <= 1080

    # Target near bottom edge -> card appears above target, below top pill clearance
    _, cy_top, _, _ = overlay.compute_card_rect((200, 990, 340, 1050), 1920, 1080)
    assert 58 <= cy_top < 990

    # Safe no-op in test environment
    assert overlay.show_guidance((10, 20, 100, 80), "Click Export") is False


# ----------------------------------------------------------------------------
# tools.py capabilities & QA regression tests
# ----------------------------------------------------------------------------
def test_parse_duration_and_timers():
    assert tools.parse_duration_seconds("5 minutes") == 300
    assert tools.parse_duration_seconds("1h30m") == 5400
    assert tools.parse_duration_seconds("1 hour 2 mins 10s") == 3730
    assert tools.parse_duration_seconds("15", 0) == 15
    assert tools.parse_duration_seconds("", 42) == 42
    assert tools.parse_duration_seconds("", 999999) == 86400
    assert tools.parse_duration_seconds("nothing") == 0

    fired = []
    cb = lambda lbl, sec: fired.append((lbl, sec))
    tools.register_timer_callback(cb)
    try:
        out = tools.execute_timer_tool("set", label="tea", seconds=1)
        assert "1 seconds" in out
        assert len(tools.get_active_timers()) >= 1
        assert "tea" in tools.execute_timer_tool("list")
        cancel_out = tools.execute_timer_tool("cancel", label="tea")
        assert "Cancelled" in cancel_out
    finally:
        if cb in tools._timer_callbacks:
            tools._timer_callbacks.remove(cb)


def test_notes_lifecycle_and_large_index(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "NOTES_FILE", str(tmp_path / "notes.json"))
    assert "no saved notes" in tools.execute_notes_tool("list").lower()
    for i in range(1, 7):
        assert "Saved note" in tools.execute_notes_tool("add", f"Note {i}")
    listing = tools.execute_notes_tool("read")
    # Global 1-based indices 3..6 match real list positions
    assert "3. Note 3" in listing and "6. Note 6" in listing
    deleted = tools.execute_notes_tool("delete", index=3)
    assert "Note 3" in deleted
    assert "Cleared" in tools.execute_notes_tool("clear")
    assert "no saved notes" in tools.execute_notes_tool("list").lower()


def test_file_search_and_web(tmp_path, monkeypatch):
    r1 = tmp_path / "root1"
    r2 = tmp_path / "root2"
    r1.mkdir()
    r2.mkdir()
    (r1 / "unrelated.txt").write_text("x", encoding="utf-8")
    target_file = r2 / "Aero_Architecture_Notes.txt"
    target_file.write_text("notes", encoding="utf-8")

    hits = tools.search_files("Architecture Notes", roots=[str(r1), str(r2)])
    assert hits and hits[0]["name"] == "Aero_Architecture_Notes.txt"

    opened_urls = []
    monkeypatch.setattr(tools, "launch_brave_new_tab", opened_urls.append)
    assert "Opened github.com" in tools.execute_web_tool("open_url", "github.com/adewaskar/jarvis")
    assert opened_urls[-1] == "https://github.com/adewaskar/jarvis"
    assert "Searched Google" in tools.execute_web_tool("google_search", "python fastapi sse")
    assert "google.com/search?q=python+fastapi+sse" in opened_urls[-1]
    assert "email draft" in tools.execute_web_tool("draft_email", to="dev@example.com", subject="Hi", body="Test").lower()
    assert "mail.google.com/mail/" in opened_urls[-1]


def test_app_control_and_screen_guide(monkeypatch):
    pressed = []
    monkeypatch.setattr(tools, "press", lambda *k: pressed.append(k))
    assert "Pressed ctrl+n" in tools.execute_app_tool("hotkey", "ctrl+n")
    assert pressed == [("ctrl", "n")]
    assert "Unknown key combination" in tools.execute_app_tool("hotkey", "ctrl+madeupkey")
    assert "Unknown key combination" in tools.execute_app_tool("hotkey", "ctrl++")

    monkeypatch.setattr(tools, "find_windows_by_title", lambda kw: [])
    monkeypatch.setattr(tools, "type_text", lambda txt: pytest.fail("must not type into missing target"))
    assert "couldn't find" in tools.execute_app_tool("type", target="NoSuchAppXYZ", text="hello").lower()

    monkeypatch.setattr(tools, "launch_app", lambda app: f"Opened {app}, sir.")
    assert "Opened Notepad" in tools.execute_app_tool("launch", "Notepad")

    shown = []
    monkeypatch.setattr(tools, "collect_ui_elements", lambda max_items=140: (
        {"hwnd": 1, "title": "Adobe Premiere"},
        [
            {"name": "Export All", "type": "ButtonControl", "rect": [10, 20, 80, 50], "ctrl": None, "offscreen": False},
            {"name": "Export", "type": "ButtonControl", "rect": [40, 80, 140, 120], "ctrl": None, "offscreen": False},
        ],
    ))
    monkeypatch.setattr(overlay, "show_guidance", lambda rect, **kw: shown.append((rect, kw)) or True)
    res = tools.execute_screen_guide_tool(target_text="Export", instruction="Click Export", step_label="STEP 1")
    assert "Highlighting Export" in res
    assert shown and shown[0][0] == [40, 80, 140, 120] and shown[0][1]["step"] == "STEP 1"

    monkeypatch.setattr(tools, "get_target_window", lambda: {"hwnd": 99, "title": "Visual Studio Code", "cls": "Chrome_WidgetWin_1"})
    info_all = tools.execute_system_info_tool("all")
    assert "Visual Studio Code" in info_all and info_all.endswith(", sir.")


# ----------------------------------------------------------------------------
# brain.py & core/async_llm.py fixes
# ----------------------------------------------------------------------------
class _Resp:
    def __init__(self, code, body):
        self.status_code, self._b, self.text = code, body, json.dumps(body)

    def json(self):
        return self._b


def test_vision_answer_and_screen_vision_tool(monkeypatch):
    monkeypatch.setattr(brain, "get_groq_key", lambda: "gsk_" + "x" * 30)
    monkeypatch.setattr(
        brain.requests, "get",
        lambda *a, **k: _Resp(200, {"data": [{"id": "meta-llama/llama-4-scout-17b-16e-instruct"}, {"id": "llama-3.3-70b-versatile"}]}),
    )

    seen_posts = []

    def post(url, headers=None, json=None, timeout=None):
        seen_posts.append(json)
        if json["model"] == "llama-3.3-70b-versatile":
            return _Resp(200, {"choices": [{"message": {
                "content": "",
                "tool_calls": [{"id": "1", "type": "function", "function": {
                    "name": "screen_vision",
                    "arguments": '{"question": "What app is open?"}',
                }}],
            }}]})
        return _Resp(200, {"choices": [{"message": {"content": "<think>trace</think>You have VS Code open, sir."}}]})

    monkeypatch.setattr(brain.requests, "post", post)
    monkeypatch.setattr(brain, "capture_screen_b64", lambda: ("ZmFrZQ==", 1920, 1080))
    monkeypatch.setattr(brain, "summarize_ui_context", lambda: "Active window: Visual Studio Code")

    out = brain.process_directive("what is on my screen", lambda *a: None, lambda: None)
    assert out == "You have VS Code open, sir."
    vision_call = seen_posts[-1]
    assert vision_call["model"] == "meta-llama/llama-4-scout-17b-16e-instruct"
    assert vision_call["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,ZmFrZQ==")


def test_new_tool_invalid_args_rejected_and_history_clean(monkeypatch):
    monkeypatch.setattr(brain, "get_groq_key", lambda: "gsk_" + "x" * 30)
    monkeypatch.setattr(brain, "execute_file_tool", lambda *a: pytest.fail("must not execute bad file_search"))
    monkeypatch.setattr(brain, "execute_app_tool", lambda *a: pytest.fail("must not execute bad app_control"))

    monkeypatch.setattr(brain.requests, "get", lambda *a, **k: _Resp(200, {"data": [{"id": "llama-3.3-70b-versatile"}]}))
    calls = [
        {"id": "1", "type": "function", "function": {"name": "file_search", "arguments": '{"action": "open", "query": ""}'}},
        {"id": "2", "type": "function", "function": {"name": "app_control", "arguments": '{"action": "launch", "target": ""}'}},
    ]
    monkeypatch.setattr(brain.requests, "post", lambda *a, **k: _Resp(200, {"choices": [{"message": {"content": "Running", "tool_calls": calls}}]}))
    out = brain.process_directive("do thing", lambda *a: None, lambda: None)
    assert "again" in out.lower()
    assert brain.conversation_history == []


def test_async_llm_recreates_client_across_event_loops():
    llm = AsyncStreamingLLM(api_key="test-key")

    async def get_and_close():
        c = await llm.get_client()
        assert c is not None and not c.is_closed
        return c

    c1 = asyncio.run(get_and_close())
    c2 = asyncio.run(get_and_close())
    assert c1 is not c2


# ----------------------------------------------------------------------------
# main.py partial hold, standby cleanup, echo filtering, toast rect & UI
# ----------------------------------------------------------------------------
def test_main_partial_hold_standby_and_echo(monkeypatch):
    assert main.should_hold_partial("open notepad and") is True
    assert main.should_hold_partial("search google for") is True
    assert main.should_hold_partial("open notepad now") is False
    assert main.should_hold_partial("this sentence has way more than five words and") is False

    # switch_to_standby cancels held partial timer & clears stale heard_text
    t = main.threading.Timer(60.0, lambda: None)
    t.daemon = True
    t.start()
    main._HELD_UTT.update(text="open notepad and", timer=t)
    main.STATE["heard_text"] = "old text"
    monkeypatch.setattr(main, "apply_win32_geometry", lambda *a, **k: None)
    monkeypatch.setattr(main, "play_ui_chime", lambda *a, **k: None)
    main.switch_to_standby()
    main.STATE["interrupt"].clear()
    assert main._HELD_UTT["text"] == ""
    assert main._HELD_UTT["timer"] is None
    assert main.STATE["heard_text"] == ""

    # Stopwords excluded for follow-ups while stop words never dropped
    main.LAST_SPOKEN.update(text="That is ready for you, sir.", end=time.time())
    assert main.is_hallucination("what is it") is False
    assert main.is_hallucination("stop") is False


def test_main_refresh_geometry_respects_hover_and_ui_elements(monkeypatch):
    main.STATE["hovering"] = True
    main.STATE["expanded"] = False
    monkeypatch.setattr(main, "find_process_hwnd", lambda: pytest.fail("must return early when hovering"))
    main.refresh_pill_geometry(animate=False)
    main.STATE["hovering"] = False

    _, _, _, h_idle, _ = main._target_rect(expand=False, hover=False, has_media=False, has_toast=False)
    _, _, w_t, h_t, _ = main._target_rect(expand=False, hover=False, has_media=False, has_toast=True)
    assert h_t > h_idle
    assert w_t >= 340

    ui_src = open(os.path.join(main.BASE_DIR, "ui.html"), encoding="utf-8").read()
    for token in ('id="island-toast"', 'id="pill-timer"', 'id="toast-kind"', 'id="toast-sub"',
                  "decodeText", "ACTING", "__aeroWakeGl"):
        assert token in ui_src
