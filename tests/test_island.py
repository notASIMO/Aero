"""Tests for Aero Dynamic Island, translucent HUD, multi-desktop overlay, and media controls."""
import os
import sys
import time
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main


@pytest.fixture(autouse=True)
def _reset_island_state():
    main.STATE.update({
        "expanded": False,
        "hovering": False,
        "listening": False,
        "speaking": False,
        "mode": "STANDBY",
        "media": {"active": False, "playing": False, "title": "", "artist": "", "album": "", "position": 0.0, "duration": 0.0},
        "toast": {"title": "", "subtitle": "", "kind": "DONE", "until": 0.0},
        "ghost": False,
        "opacity": 0.78,
        "war_opacity": 0.88,
        "pill_offset": [0, 0],
        "persona": "jarvis",
        "reply_text": "",
        "reply_hold_until": 0.0,
    })
    main.STATE["interrupt"].clear()
    yield


def test_target_rect_presets():
    k = main.get_dpi_scale()
    # Idle
    x, y, w, h, r = main._target_rect(expand=False, hover=False, has_media=False)
    assert y == int(6 * k)
    assert h == int(36 * k)
    assert r == h // 2

    # Listening pill
    _, _, w_l, h_l, _ = main._target_rect(expand=False, hover=False, has_media=False, listening=True)
    assert w_l > w
    assert h_l == int(38 * k)

    # Toast pill
    _, _, w_t, h_t, _ = main._target_rect(expand=False, hover=False, has_media=False, has_toast=True)
    assert w_t >= 340
    assert h_t == int(72 * k)

    # Media pill
    x_m, y_m, w_m, h_m, r_m = main._target_rect(expand=False, hover=False, has_media=True)
    assert y_m == int(6 * k)
    assert w_m > w
    assert h_m == int(38 * k)

    # Hover card
    x_h, y_h, w_h, h_h, r_h = main._target_rect(expand=False, hover=True)
    assert y_h == int(6 * k)
    assert w_h == int(420 * k)
    assert h_h == int(164 * k)

    # Pill offset moves top pill without shifting expanded war room
    main.STATE["pill_offset"] = [40, 20]
    x_off, y_off, _, _, _ = main._target_rect(expand=False, hover=False)
    assert x_off >= 0 and y_off > y

    # War room (fullscreen desktop work area)
    wx, wy, ww, wh = main._get_work_area()
    x_w, y_w, w_w, h_w, r_w = main._target_rect(expand=True)
    assert (x_w, y_w, w_w, h_w) == (wx, wy, ww, wh)
    assert w_w >= int(960 * k) and h_w >= int(620 * k)
    assert r_w == int(12 * k)


def test_desired_opacity_states():
    # Default translucent standby pill
    assert main.desired_opacity() == pytest.approx(0.78)

    # Listening / toast translucent highlight
    main.STATE["listening"] = True
    assert main.desired_opacity() == pytest.approx(0.84)

    main.STATE["listening"] = False
    main.STATE["hovering"] = True
    assert main.desired_opacity() == pytest.approx(0.90)

    # Background media retains user-configured translucent pill opacity (never opaque 1.0 block)
    main.STATE["hovering"] = False
    main.STATE["media"] = {"active": True, "playing": True}
    assert main.desired_opacity() == pytest.approx(0.78)

    # Toast bump
    main.STATE["toast"] = {"title": "DONE", "subtitle": "ok", "kind": "DONE", "until": time.time() + 10.0}
    assert main.desired_opacity() == pytest.approx(0.84)

    # Ghost click-through drops collapsed opacity to 0.48
    main.STATE["ghost"] = True
    assert main.desired_opacity() == pytest.approx(0.48)

    # War room uses war_opacity even if ghost was toggled
    main.STATE["expanded"] = True
    assert main.desired_opacity() == pytest.approx(0.88)


def test_js_api_surface():
    api = main.AeroJsApi()
    for method in (
        "set_expanded", "toggle_deck", "set_island_hover",
        "media_toggle", "media_next", "media_prev",
        "activate_listening", "enter_standby", "submit_text", "save_key",
        "toggle_ghost", "set_opacity", "set_persona", "reset_chat",
        "move_island", "reset_position", "quick_action", "kill_aero",
        "list_mic_devices", "set_mic_device", "focus_input",
    ):
        assert hasattr(api, method)
        assert callable(getattr(api, method))


def test_ui_html_dynamic_island_structure():
    ui_path = os.path.join(main.BASE_DIR, "ui.html")
    assert os.path.exists(ui_path)
    content = open(ui_path, encoding="utf-8").read()

    # Essential Dynamic Island DOM elements
    for el_id in (
        'id="island-container"', 'id="island-pill"', 'id="island-expanded"',
        'id="hov-cmd"', 'id="hov-grip"',
        'id="btn-play"', 'id="btn-prev"', 'id="btn-next"', 'id="hov-fill"',
        'id="war"', 'id="chat-feed"', 'id="jump-latest"', 'id="log"',
        'id="pill-art-img"', 'id="hov-art-img"', '--song-c1', 'media-sync',
    ):
        assert el_id in content

    assert 'AERO OS' in content
    for agent in ("AERO", "ATLAS", "NOVA", "SENTINEL", "PULSE", "VIBE"):
        assert agent in content


