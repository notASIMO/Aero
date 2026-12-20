"""Tests for the automated Instagram Reel inspection pipeline."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / ".agent" / "scripts" / "fetch_reel.py"

_spec = importlib.util.spec_from_file_location("fetch_reel", SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
fetch_reel = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch_reel)


def test_rule_and_gitignore_configured() -> None:
    """Verify .gitignore excludes temp artifacts and the permanent rule exists cleanly."""
    gitignore_lines = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".agent/tmp_reel/" in gitignore_lines
    assert ".agent/cookies.txt" in gitignore_lines
    assert gitignore_lines.count("powershell.bat") == 1

    rule_path = REPO_ROOT / ".agent" / "rules" / "instagram_reels.md"
    assert rule_path.is_file()
    rule_text = rule_path.read_text(encoding="utf-8")
    assert "instagram.com/reel/" in rule_text
    assert "instagram.com/p/" in rule_text
    assert "python .agent/scripts/fetch_reel.py" in rule_text
    assert ".agent/tmp_reel/transcript.txt" in rule_text
    assert ".agent/tmp_reel/frames/" in rule_text


def test_validate_inputs_checks_scheme_host_and_fps() -> None:
    """Verify URL domain/scheme validation and finite positive FPS enforcement."""
    assert fetch_reel._validate_inputs("HTTPS://www.instagram.com/reel/abc/", 1.0).startswith("HTTPS://")
    assert fetch_reel._validate_inputs("https://instagr.am/p/xyz/", 2.0) == "https://instagr.am/p/xyz/"

    for bad_url in ("", "not-a-url", "https://", "https://example.com/reel/123"):
        with pytest.raises(ValueError):
            fetch_reel._validate_inputs(bad_url, 1.0)

    for bad_fps in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            fetch_reel._validate_inputs("https://www.instagram.com/reel/abc/", bad_fps)


def test_format_ts_handles_rounding_rollover() -> None:
    """Verify timestamp formatting rolls 59.996 cleanly to 01:00.00 instead of 00:60.00."""
    assert fetch_reel._format_ts(0.0) == "00:00.00"
    assert fetch_reel._format_ts(59.996) == "01:00.00"
    assert fetch_reel._format_ts(125.5) == "02:05.50"
    assert fetch_reel._format_ts(-2.0) == "00:00.00"


def test_find_ffmpeg_and_curl_cffi_available() -> None:
    """Verify ffmpeg resolves and curl_cffi is installed for yt-dlp impersonation."""
    import curl_cffi  # noqa: F401

    ffmpeg_exe = fetch_reel._find_ffmpeg()
    assert Path(ffmpeg_exe).is_file()


def test_find_downloaded_videos_ordering_and_mp4_preference(tmp_path: Path) -> None:
    """Verify _find_downloaded_videos returns natural order or prefers reel.mp4."""
    (tmp_path / "reel_02.mp4").write_bytes(b"2222")
    (tmp_path / "reel_01.mp4").write_bytes(b"1111")
    (tmp_path / "reel_10.mp4").write_bytes(b"1010")
    found = fetch_reel._find_downloaded_videos(tmp_path)
    assert [p.name for p in found] == ["reel_01.mp4", "reel_02.mp4", "reel_10.mp4"]

    mp4 = tmp_path / "reel.mp4"
    mp4.write_bytes(b"123")
    assert fetch_reel._find_downloaded_videos(tmp_path) == [mp4]


def test_cleanup_partial_downloads_tolerates_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify locked temporary files do not crash cookie retry loop."""
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    locked = tmp_path / "locked.part"
    locked.write_bytes(b"partial")

    orig_unlink = Path.unlink

    def fake_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "locked.part":
            raise PermissionError("locked by antivirus")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fake_unlink)
    fetch_reel._cleanup_partial_downloads(tmp_path, frames_dir)
    assert locked.exists()


def test_download_media_falls_back_through_cookies_and_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify cookie retry chain, timeout tolerance, and photo post fallback."""
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    calls: list[list[str]] = []

    def fake_run_video(cmd: list[str], **_kwargs):
        calls.append(cmd)
        assert _kwargs.get("timeout") == fetch_reel.DOWNLOAD_TIMEOUT_SEC
        if "--cookies-from-browser" in cmd and "chrome" in cmd:
            (tmp_path / "reel_01.mp4").write_bytes(b"fake-mp4-data")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "--cookies-from-browser" not in cmd:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=120)
        return SimpleNamespace(returncode=1, stdout="", stderr="login required")

    monkeypatch.setattr(subprocess, "run", fake_run_video)
    videos, images = fetch_reel._download_media(
        "https://www.instagram.com/reel/demo123/",
        tmp_path,
        tmp_path,
        frames_dir,
        r"C:\ffmpeg\bin\ffmpeg.exe",
    )
    assert videos == [tmp_path / "reel_01.mp4"]
    assert images == []
    assert len(calls) == 3
    assert "brave" in calls[1]
    assert "chrome" in calls[2]

    # Photo-only /p/ post fallback
    def fake_run_photo(cmd: list[str], **_kwargs):
        if "--write-thumbnail" in cmd:
            img = frames_dir / "post_0001.jpg"
            img.write_bytes(b"\xff\xd8\xff\xe0jpeg")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="ERROR: There is no video in this post")

    monkeypatch.setattr(subprocess, "run", fake_run_photo)
    videos2, images2 = fetch_reel._download_media(
        "https://www.instagram.com/p/photo123/",
        tmp_path,
        tmp_path,
        frames_dir,
        r"C:\ffmpeg\bin\ffmpeg.exe",
    )
    assert videos2 == []
    assert [p.name for p in images2] == ["post_0001.jpg"]


def test_download_media_raises_when_all_strategies_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify clear RuntimeError lists every failed strategy."""
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stdout="", stderr="403 Forbidden"),
    )
    with pytest.raises(RuntimeError, match="Failed to download Instagram media"):
        fetch_reel._download_media(
            "https://www.instagram.com/reel/fail/",
            tmp_path,
            tmp_path,
            frames_dir,
            r"C:\ffmpeg\bin\ffmpeg.exe",
        )


def test_extract_frames_subsecond_fallback_and_silent_audio(tmp_path: Path) -> None:
    """Verify real ffmpeg handles both 2.2s and 0.2s clips cleanly."""
    ff = fetch_reel._find_ffmpeg()
    video = tmp_path / "clip.mp4"
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()

    subprocess.run(
        [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=160x120:d=2.2:r=10",
            "-c:v", "libx264", str(video),
        ],
        check=True,
    )
    frames = fetch_reel._extract_frames_from_video(ff, video, frames_dir, fps=1.0)
    assert len(frames) >= 2
    assert all(f.suffix == ".jpg" and f.stat().st_size > 0 for f in frames)

    # Sub-second clip (<0.5s) exercises single-frame fallback
    short_video = tmp_path / "short.mp4"
    short_frames_dir = tmp_path / "short_frames"
    short_frames_dir.mkdir()
    subprocess.run(
        [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=red:s=160x120:d=0.2:r=10",
            "-c:v", "libx264", str(short_video),
        ],
        check=True,
    )
    short_frames = fetch_reel._extract_frames_from_video(ff, short_video, short_frames_dir, fps=1.0)
    assert len(short_frames) == 1

    audio_path = tmp_path / "audio.wav"
    has_audio = fetch_reel._extract_audio(ff, video, audio_path)
    assert has_audio is False
    transcript = fetch_reel._transcribe_audio(
        audio_path, "base", "https://www.instagram.com/reel/silent/", has_audio
    )
    assert "[No audio track detected in video]" in transcript


def test_extract_audio_and_transcribe_with_audio_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generate a real MP4 with audio, decode PCM16 WAV cleanly, and transcribe via WhisperModel."""
    ff = fetch_reel._find_ffmpeg()
    video = tmp_path / "with_audio.mp4"
    subprocess.run(
        [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=blue:s=160x120:d=1.2:r=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.2",
            "-shortest", "-c:v", "libx264", "-c:a", "aac", str(video),
        ],
        check=True,
    )

    audio_path = tmp_path / "audio.wav"
    assert fetch_reel._extract_audio(ff, video, audio_path) is True
    samples = fetch_reel._load_wav_float32(audio_path)
    assert samples.ndim == 1
    assert samples.size > 16000
    assert float(samples.max()) <= 1.0 and float(samples.min()) >= -1.0

    class FakeWhisperModel:
        def __init__(self, model_name: str, device: str = "cpu", compute_type: str = "int8"):
            self.model_name = model_name

        def transcribe(
            self,
            audio,
            beam_size: int = 5,
            word_timestamps: bool = True,
            vad_filter: bool = False,
            condition_on_previous_text: bool = False,
        ):
            assert hasattr(audio, "dtype")
            assert condition_on_previous_text is False
            seg = SimpleNamespace(start=0.0, end=1.1, text="Hello Aero test.")
            info = SimpleNamespace(language="en", language_probability=0.99, duration=1.2)
            return iter([seg]), info

    import faster_whisper

    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeWhisperModel)
    out = fetch_reel._transcribe_audio(
        audio_path, "base", "https://www.instagram.com/reel/abc/", has_audio=True
    )
    assert "Hello Aero test." in out
    assert "[00:00.00 -> 00:01.10]" in out

    # Empty segments case
    class SilentWhisperModel(FakeWhisperModel):
        def transcribe(
            self,
            audio,
            beam_size: int = 5,
            word_timestamps: bool = True,
            vad_filter: bool = False,
            condition_on_previous_text: bool = False,
        ):
            info = SimpleNamespace(language="en", language_probability=0.4, duration=1.2)
            return iter([]), info

    monkeypatch.setattr(faster_whisper, "WhisperModel", SilentWhisperModel)
    out_empty = fetch_reel._transcribe_audio(
        audio_path, "base", "https://www.instagram.com/reel/music/", has_audio=True
    )
    assert "[No intelligible speech detected in audio track]" in out_empty


def test_main_success_and_error_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """Verify main() prints frames/transcript on success and exits 1 on invalid inputs."""
    assert fetch_reel.main(["not-a-valid-url"]) == 1

    fake_frames = [tmp_path / "frame_0001.jpg"]
    fake_tx = tmp_path / "transcript.txt"
    monkeypatch.setattr(
        fetch_reel,
        "inspect_reel",
        lambda url, fps=1.0, model_name="base", cookies_file=None: (
            fake_frames,
            fake_tx,
            "Sample Transcript Line\n",
        ),
    )
    code = fetch_reel.main(["https://www.instagram.com/reel/ok123/"])
    assert code == 0
    captured = capsys.readouterr().out
    assert "frame_0001.jpg" in captured
    assert "Sample Transcript Line" in captured
