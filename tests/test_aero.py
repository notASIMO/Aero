"""Platform-independent tests (run anywhere: python -m pytest tests -q). Windows-only layers are mocked."""
import os, sys, math, array, json, time, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pytest
import tools, brain


# ---------------- tools: pure selection logic ----------------
@pytest.mark.parametrize("word,total,idx", [
    ("first", 5, 0), ("", 5, 0), ("second", 5, 1), ("3rd", 5, 2), ("last", 5, 4),
    ("the last one", 5, 4), ("fifth", 3, 2), ("second", 0, 0), ("bottom", 2, 1)])
def test_ordinals(word, total, idx):
    assert tools.resolve_ordinal(word, total) == idx


def test_title_matching_tolerates_asr_typos():
    c = [{"name": "Play Shape of You by Ed Sheeran"}, {"name": "Play Sapphire by Ed Sheeran"}, {"name": "Play Perfect by Ed Sheeran"}]
    assert tools.pick_candidate(c, title="sapphire")["name"].startswith("Play Sapphire")
    assert tools.pick_candidate(c, title="safire")["name"].startswith("Play Sapphire")   # typo
    assert tools.pick_candidate(c, title="completely unrelated song") is None
    assert tools.pick_candidate(c, ordinal="last")["name"].startswith("Play Perfect")
    assert tools.pick_candidate([], ordinal="first") is None


def test_video_id_and_labels():
    assert tools.extract_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=3") == "dQw4w9WgXcQ"
    assert tools.extract_video_id("https://www.youtube.com/shorts/abc") == ""
    assert tools.spotify_play_label("Play Sapphire by Ed Sheeran") == "Sapphire"


def test_no_hardcoded_pixel_ratios_left():
    src = open(os.path.join(os.path.dirname(tools.__file__), "tools.py"), encoding="utf-8").read()
    for bad in ("sh * 0.", "sw * 0.", "pyautogui", "main_viewport_only"):
        assert bad not in src


# ---------------- brain: model discovery + tool calling ----------------
class R:
    def __init__(self, code, body, headers=None):
        self.status_code, self._b, self.headers, self.text = code, body, headers or {}, json.dumps(body)
    def json(self): return self._b


def ok(content="", calls=None):
    m = {"role": "assistant", "content": content}
    if calls: m["tool_calls"] = calls
    return R(200, {"choices": [{"message": m}]})


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    brain.MODELS.__init__()
    brain.conversation_history.clear()
    monkeypatch.setattr(brain, "get_groq_key", lambda: "gsk_" + "x" * 30)
    monkeypatch.setattr(brain, "log_comms", lambda *a, **k: None)


def fake_net(monkeypatch, models, chat):
    monkeypatch.setattr(brain.requests, "get", lambda *a, **k: R(200, {"data": [{"id": m, "active": True} for m in models]}))
    seen = []
    def post(url, headers=None, json=None, timeout=None):
        seen.append(json); return chat(json)
    monkeypatch.setattr(brain.requests, "post", post)
    return seen


def notify(*a): pass


def test_only_models_listed_by_api_are_tried(monkeypatch):
    seen = fake_net(monkeypatch, ["whisper-large-v3", "openai/gpt-oss-20b", "llama-guard-4"], lambda j: ok("Hello, sir."))
    out = brain.process_directive("Hello", notify, lambda: None)
    assert out == "Hello, sir."
    assert [s["model"] for s in seen] == ["openai/gpt-oss-20b"]          # 8b-instant etc. never requested
    assert "tool_calls" not in str(seen[0]["messages"])


def test_404_model_is_banned_and_next_one_used(monkeypatch):
    def chat(j):
        if j["model"] == "llama-3.3-70b-versatile":
            return R(404, {"error": {"code": "model_not_found", "message": "gone"}})
        return ok("Fine, sir.")
    seen = fake_net(monkeypatch, ["llama-3.3-70b-versatile", "openai/gpt-oss-120b"], chat)
    assert brain.process_directive("debug question", notify, lambda: None) == "Fine, sir."
    seen.clear()
    brain.process_directive("again", notify, lambda: None)
    assert [s["model"] for s in seen] == ["openai/gpt-oss-120b"]          # dead model stays sidelined


def test_greeting_never_runs_a_tool(monkeypatch):
    called = []
    for n in ("execute_spotify_tool", "execute_youtube_tool", "execute_ui_click_tool", "execute_os_tool", "execute_subagent_tool"):
        monkeypatch.setattr(brain, n, lambda *a, _n=n, **k: called.append(_n) or "x")
    fake_net(monkeypatch, ["llama-3.3-70b-versatile"], lambda j: ok("Hello, sir. How can I help?"))
    assert "Hello" in brain.process_directive("Hello", notify, lambda: None)
    assert called == []


def test_native_tool_call_executes_with_ordinal(monkeypatch):
    got = {}
    monkeypatch.setattr(brain, "execute_youtube_tool", lambda a, q, o, t: got.update(a=a, q=q, o=o, t=t) or "Playing it, sir.")
    call = [{"id": "1", "type": "function", "function": {"name": "youtube", "arguments": json.dumps({"action": "play_video", "ordinal": "last"})}}]
    fake_net(monkeypatch, ["llama-3.3-70b-versatile"], lambda j: ok("", call))
    assert brain.process_directive("play the last video on youtube", notify, lambda: None) == "Playing it, sir."
    assert got == {"a": "play_video", "q": "", "o": "last", "t": ""}


def test_invalid_tool_args_are_rejected_not_executed(monkeypatch):
    monkeypatch.setattr(brain, "execute_spotify_tool", lambda *a: pytest.fail("must not run"))
    call = [{"function": {"name": "spotify", "arguments": "{not json"}}]
    fake_net(monkeypatch, ["llama-3.3-70b-versatile"], lambda j: ok("", call))
    assert "again" in brain.process_directive("uh", notify, lambda: None).lower()


def test_tool_use_failed_falls_back_to_plain_chat(monkeypatch):
    def chat(j):
        return R(400, {"error": {"code": "tool_use_failed"}}) if "tools" in j else ok("Plain answer, sir.")
    fake_net(monkeypatch, ["llama-3.3-70b-versatile", "openai/gpt-oss-20b"], chat)
    assert brain.process_directive("why did it crash", notify, lambda: None) == "Plain answer, sir."


def test_total_outage_returns_spoken_message_not_exception(monkeypatch):
    def boom(*a, **k): raise brain.requests.ConnectionError("down")
    monkeypatch.setattr(brain.requests, "get", boom)
    monkeypatch.setattr(brain.requests, "post", boom)
    assert "can't reach" in brain.process_directive("hello", notify, lambda: None)


# ---------------- main: STT filtering, wake word, VAD ----------------
@pytest.fixture
def m(monkeypatch):
    import main
    monkeypatch.setattr(main, "log_comms", lambda *a, **k: None)
    return main


def test_whisper_echo_hallucination_is_dropped(m):
    assert m.is_hallucination("Aero, Aero, Aero, Aero, Aero, Aero, Aero.")
    assert m.is_hallucination("Thank you.")
    assert m.is_hallucination("hello", [{"no_speech_prob": 0.9, "avg_logprob": -1.4}])
    assert m.is_hallucination("la la la la la", [{"compression_ratio": 3.1}])
    assert not m.is_hallucination("play sapphire on spotify", [{"no_speech_prob": 0.01, "avg_logprob": -0.2, "compression_ratio": 1.2}])


def test_transcribe_sends_no_prompt(m, monkeypatch):
    sent = {}
    import requests
    class S:
        def post(self, url, **kw): sent.update(kw["data"]); return R(200, {"text": "play sapphire", "segments": []})
    m._http = S()
    monkeypatch.setattr(m, "get_groq_key", lambda: "gsk_" + "x" * 30)
    monkeypatch.setattr(m, "pick_stt_model", lambda: "whisper-large-v3-turbo")
    assert m.transcribe(b"\0\0" * 1600, 16000) == "play sapphire"
    assert "prompt" not in sent and sent["model"] == "whisper-large-v3-turbo"


def test_own_tts_echo_is_dropped(m):
    m.LAST_SPOKEN.update(text="Playing Sapphire on Spotify, sir.", end=time.time())
    assert m.is_hallucination("playing sapphire on spotify sir")
    m.LAST_SPOKEN.update(text="", end=0)


@pytest.mark.parametrize("text,ok,rest", [
    ("Hey Aero play sapphire", True, "play sapphire"), ("Jarvis, open YouTube", True, "open YouTube"),
    ("aero", True, ""), ("Hey arrow what's up", True, "what's up"),
    ("Hey hey hey hey hey aro standby", True, "standby"),
    ("the arrow flew past", False, ""), ("I think the hero won", False, ""), ("play some music", False, "")])
def test_wake_word(m, text, ok, rest):
    assert m.find_wake(text) == (ok, rest)


class FakeStream:
    def __init__(self, frames): self.f = iter(frames)
    def read(self, n, exception_on_overflow=False):
        try: return next(self.f)
        except StopIteration: raise EOFError


def pcm(amp, n=480, phase=0):
    return array.array("h", [int(amp * math.sin((i + phase) * 0.35)) for i in range(n)]).tobytes()


def run_engine(m, frames, speaking=lambda: False):
    got, barge = [], []
    eng = m.VoiceEngine(got.append, speaking, lambda: barge.append(1), lambda r: None)
    try: eng._loop(FakeStream(frames))
    except EOFError: pass
    return got, barge, eng


def test_vad_ignores_silence_and_short_clicks(m):
    got, _, _ = run_engine(m, [pcm(30)] * 60 + [pcm(4000)] * 4 + [pcm(30)] * 40)
    assert got == []


def test_vad_captures_utterance_with_preroll_and_trailing_trim(m):
    quiet = [pcm(40)] * 40
    speech = [pcm(4000, phase=i) for i in range(30)]
    got, _, _ = run_engine(m, quiet + speech + [pcm(40)] * 40)
    assert len(got) == 1
    audio, rate = got[0]
    frames = len(audio) // 960
    assert 30 + 10 <= frames <= 30 + 15 + 8          # speech + preroll + trimmed tail, not the whole recording
    assert audio[:960] != b"\0" * 960


def test_barge_in_requires_loud_sustained_speech_while_speaking(m):
    quiet = [pcm(40)] * 40
    echo = [pcm(900)] * 40                       # speaker bleed: must NOT barge in
    got, barge, _ = run_engine(m, quiet + echo + [pcm(40)] * 30, speaking=lambda: True)
    assert barge == [] and got == []
    loud = [pcm(6000, phase=i) for i in range(30)]
    got, barge, _ = run_engine(m, quiet + loud + [pcm(40)] * 40, speaking=lambda: True)
    assert barge == [1] and len(got) == 1


def test_mute_window_blocks_post_tts_tail(m):
    got, barge, eng = [], [], None
    eng = m.VoiceEngine(got.append, lambda: False, lambda: None, lambda r: None)
    eng.mute_until = time.time() + 60
    try: eng._loop(FakeStream([pcm(30)] * 40 + [pcm(5000, phase=i) for i in range(30)] + [pcm(30)] * 40))
    except EOFError: pass
    assert got == []
