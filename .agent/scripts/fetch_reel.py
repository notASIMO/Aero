#!/usr/bin/env python3
"""Download and inspect an Instagram Reel or Post (video/images, 1 fps frames, and transcript)."""

from __future__ import annotations

import argparse
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4v")
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
ALLOWED_HOSTS = ("instagram.com", "instagr.am")
DOWNLOAD_TIMEOUT_SEC = 120
FFMPEG_TIMEOUT_SEC = 60


def _configure_stdio() -> None:
    """Ensure UTF-8 console output on Windows so transcripts never crash."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _validate_inputs(url: str, fps: float) -> str:
    """Validate URL scheme/host and positive finite frame extraction rate."""
    clean_url = url.strip()
    parsed = urlparse(clean_url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    is_instagram_host = host in ALLOWED_HOSTS or any(
        host.endswith(f".{domain}") for domain in ALLOWED_HOSTS
    )
    if scheme not in ("http", "https") or not host or not is_instagram_host:
        raise ValueError(
            f"Expected a valid http(s) Instagram URL (instagram.com or instagr.am), got: {url!r}"
        )
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError(f"Expected positive finite --fps value, got: {fps!r}")
    return clean_url


def _clear_directory(target_dir: Path) -> None:
    """Remove stale artifacts in target_dir and fail loudly if Windows locks block cleanup."""
    if target_dir.exists():
        def _onerror(func, path, exc_info):
            raise exc_info[1]

        shutil.rmtree(target_dir, onerror=_onerror)


def _find_ffmpeg() -> str:
    """Locate ffmpeg from PATH, WinGet package directory, or imageio-ffmpeg."""
    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path

    winget_root = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages"
    if winget_root.is_dir():
        for candidate in winget_root.glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe"):
            if candidate.is_file():
                return str(candidate)

    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass

    raise RuntimeError(
        "ffmpeg executable not found. Install it via "
        "'winget install -e --id Gyan.FFmpeg' or 'pip install imageio-ffmpeg'."
    )


def _find_downloaded_videos(tmp_dir: Path) -> list[Path]:
    """Locate downloaded video files inside tmp_dir in natural playback order."""
    preferred = tmp_dir / "reel.mp4"
    if preferred.is_file() and preferred.stat().st_size > 0:
        return [preferred]

    candidates = [
        p
        for p in tmp_dir.iterdir()
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS and p.stat().st_size > 0
    ]
    candidates.sort(key=lambda p: (_natural_key(p.name), -p.stat().st_size))
    return candidates


def _natural_key(name: str) -> list[int | str]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def _cleanup_partial_downloads(tmp_dir: Path, keep_dir: Path) -> None:
    """Remove partial files left by a failed yt-dlp attempt while tolerating locked files."""
    for item in tmp_dir.iterdir():
        if item == keep_dir:
            continue
        try:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)
        except OSError:
            pass


def _auth_strategies(repo_root: Path, cookies_file: str | None) -> list[tuple[str, str | None]]:
    """Build ordered authentication strategies for yt-dlp."""
    strategies: list[tuple[str, str | None]] = [("none", None)]
    default_cookies = repo_root / ".agent" / "cookies.txt"
    resolved_cookie = Path(cookies_file) if cookies_file else (default_cookies if default_cookies.is_file() else None)
    if resolved_cookie and resolved_cookie.is_file():
        strategies.append(("file", str(resolved_cookie)))
    for browser in ("brave", "chrome", "edge", "firefox"):
        strategies.append(("browser", browser))
    return strategies


def _download_images_fallback(
    url: str,
    frames_dir: Path,
    ffmpeg_arg: str,
    auth_mode: str,
    auth_val: str | None,
) -> list[Path]:
    """Download image-only /p/ post thumbnails directly into frames_dir when no video stream exists."""
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--playlist-items",
        "1:10",
        "--skip-download",
        "--write-thumbnail",
        "--convert-thumbnails",
        "jpg",
        "--ignore-no-formats-error",
        "--ffmpeg-location",
        ffmpeg_arg,
        "-o",
        str(frames_dir / "post_%(autonumber)04d.%(ext)s"),
    ]
    if auth_mode == "file" and auth_val:
        cmd.extend(["--cookies", auth_val])
    elif auth_mode == "browser" and auth_val:
        cmd.extend(["--cookies-from-browser", auth_val])
    cmd.append(url)

    try:
        subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=DOWNLOAD_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        return []

    images = [
        p
        for p in frames_dir.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS and p.stat().st_size > 0
    ]
    images.sort(key=lambda p: _natural_key(p.name))
    return images


def _download_media(
    url: str,
    repo_root: Path,
    tmp_dir: Path,
    frames_dir: Path,
    ffmpeg_exe: str,
    cookies_file: str | None = None,
) -> tuple[list[Path], list[Path]]:
    """Download Instagram video(s) or fallback images; return (videos, direct_images)."""
    strategies = _auth_strategies(repo_root, cookies_file)
    errors: list[str] = []

    ffmpeg_arg = (
        str(Path(ffmpeg_exe).parent)
        if Path(ffmpeg_exe).name.lower() == "ffmpeg.exe"
        else str(ffmpeg_exe)
    )

    for auth_mode, auth_val in strategies:
        _cleanup_partial_downloads(tmp_dir, frames_dir)
        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--playlist-items",
            "1:10",
            "--no-part",
            "--ffmpeg-location",
            ffmpeg_arg,
            "-f",
            "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
            "--merge-output-format",
            "mp4",
            "-o",
            str(tmp_dir / "reel_%(autonumber)02d.%(ext)s"),
        ]
        if auth_mode == "file" and auth_val:
            cmd.extend(["--cookies", auth_val])
            label = f"cookies-file={auth_val}"
        elif auth_mode == "browser" and auth_val:
            cmd.extend(["--cookies-from-browser", auth_val])
            label = f"cookies={auth_val}"
        else:
            label = "unauthenticated"
        cmd.append(url)

        print(f"[fetch_reel] Downloading media ({label})...")
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=DOWNLOAD_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired:
            msg = f"timed out after {DOWNLOAD_TIMEOUT_SEC}s"
            errors.append(f"{label}: {msg}")
            print(f"[fetch_reel] Download attempt failed ({label}): {msg}", file=sys.stderr)
            continue

        videos = _find_downloaded_videos(tmp_dir)
        if proc.returncode == 0 and videos:
            print(f"[fetch_reel] Download succeeded ({label}): {len(videos)} file(s)")
            return videos, []

        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        if "there is no video in this post" in detail.lower():
            images = _download_images_fallback(url, frames_dir, ffmpeg_arg, auth_mode, auth_val)
            if images:
                print(f"[fetch_reel] Downloaded {len(images)} image(s) for photo post ({label}).")
                return [], images

        tail = " | ".join(detail.splitlines()[-3:]) if detail else "unknown error"
        errors.append(f"{label}: {tail}")
        print(f"[fetch_reel] Download attempt failed ({label}): {tail}", file=sys.stderr)

    raise RuntimeError(
        "Failed to download Instagram media across all strategies.\n  "
        + "\n  ".join(errors)
    )


def _extract_frames_from_video(
    ffmpeg_exe: str, video_path: Path, frames_dir: Path, fps: float, prefix: str = "frame"
) -> list[Path]:
    """Extract frame snapshots as JPG images from one video using ffmpeg."""
    pattern = str(frames_dir / f"{prefix}_%04d.jpg")
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-vf",
        f"fps={fps},format=yuvj420p",
        "-strict",
        "unofficial",
        "-q:v",
        "2",
        pattern,
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=FFMPEG_TIMEOUT_SEC,
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg frame extraction failed: {res.stderr.strip()}")

    frames = [p for p in frames_dir.glob(f"{prefix}_*.jpg") if p.is_file()]
    if not frames:
        fallback = frames_dir / f"{prefix}_0001.jpg"
        fb_cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-vf",
            "format=yuvj420p",
            "-strict",
            "unofficial",
            "-vframes",
            "1",
            "-q:v",
            "2",
            str(fallback),
        ]
        fb_res = subprocess.run(
            fb_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=FFMPEG_TIMEOUT_SEC,
        )
        if fb_res.returncode != 0:
            raise RuntimeError(
                f"ffmpeg single-frame fallback failed: {fb_res.stderr.strip()}"
            )
        if fallback.is_file() and fallback.stat().st_size > 0:
            frames = [fallback]

    frames.sort(key=lambda p: _natural_key(p.name))
    return frames


def _extract_audio(ffmpeg_exe: str, video_path: Path, audio_path: Path) -> bool:
    """Extract 16 kHz mono WAV audio; return False only when video lacks an audio stream."""
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(audio_path),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=FFMPEG_TIMEOUT_SEC,
    )
    if res.returncode != 0:
        err = res.stderr.strip()
        if "does not contain any stream" in err.lower():
            return False
        raise RuntimeError(f"ffmpeg audio extraction failed: {err or f'exit {res.returncode}'}")
    return audio_path.is_file() and audio_path.stat().st_size > 44


def _format_ts(seconds: float) -> str:
    """Format timestamp cleanly in MM:SS.cc without 60-second rounding overflow."""
    total_cs = max(0, round(seconds * 100))
    mins, rem_cs = divmod(total_cs, 6000)
    secs = rem_cs / 100.0
    return f"{mins:02d}:{secs:05.2f}"


def _load_wav_float32(audio_path: Path):
    """Load 16 kHz mono PCM16 WAV as a normalized float32 NumPy array."""
    import wave
    import numpy as np

    with wave.open(str(audio_path), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2 or wf.getframerate() != 16000:
            raise ValueError(
                f"Expected 16 kHz mono 16-bit WAV, got {wf.getnchannels()}ch "
                f"{wf.getsampwidth() * 8}-bit @ {wf.getframerate()} Hz"
            )
        raw = wf.readframes(wf.getnframes())
    if not raw:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def _load_whisper_model(model_name: str):
    """Instantiate CPU faster-whisper model with compute-type fallback."""
    from faster_whisper import WhisperModel

    last_err: Exception | None = None
    for compute_type in ("int8", "float32"):
        try:
            return WhisperModel(model_name, device="cpu", compute_type=compute_type)
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Failed to initialize faster-whisper model {model_name!r}: {last_err}")


def _transcribe_audio(
    audio_path: Path, model_name: str, source_url: str, has_audio: bool
) -> str:
    """Transcribe extracted audio verbatim using faster-whisper."""
    if not has_audio:
        return (
            f"Source URL: {source_url}\n"
            f"Language: none (no audio track detected in media)\n\n"
            f"[No audio track detected in video]\n"
        )

    audio_samples = _load_wav_float32(audio_path)
    if audio_samples.size == 0:
        return (
            f"Source URL: {source_url}\n"
            f"Language: none (empty audio track)\n\n"
            f"[No audio track detected in video]\n"
        )

    model = _load_whisper_model(model_name)
    segments_iter, info = model.transcribe(
        audio_samples,
        beam_size=5,
        word_timestamps=True,
        vad_filter=False,
        condition_on_previous_text=False,
    )
    segments = list(segments_iter)

    lang = getattr(info, "language", "unknown")
    prob = getattr(info, "language_probability", 0.0)
    duration = getattr(info, "duration", 0.0)

    full_text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
    if not full_text:
        full_text = "[No intelligible speech detected in audio track]"

    timeline_lines: list[str] = []
    for seg in segments:
        text = seg.text.strip()
        if text:
            timeline_lines.append(
                f"[{_format_ts(seg.start)} -> {_format_ts(seg.end)}] {text}"
            )

    parts = [
        f"Source URL: {source_url}",
        f"Model: faster-whisper ({model_name})",
        f"Detected Language: {lang} (p={prob:.2f}) | Duration: {duration:.2f}s",
        "",
        "=== FULL TRANSCRIPT ===",
        full_text,
    ]
    if timeline_lines:
        parts.extend(["", "=== TIMELINE ===", *timeline_lines])
    return "\n".join(parts) + "\n"


def inspect_reel(
    url: str,
    fps: float = 1.0,
    model_name: str = "base",
    cookies_file: str | None = None,
) -> tuple[list[Path], Path, str]:
    """Download an Instagram Reel/Post, extract frames, transcribe audio, and save artifacts."""
    clean_url = _validate_inputs(url, fps)
    ffmpeg_exe = _find_ffmpeg()

    repo_root = Path(__file__).resolve().parent.parent.parent
    tmp_dir = repo_root / ".agent" / "tmp_reel"
    frames_dir = tmp_dir / "frames"
    audio_path = tmp_dir / "audio.wav"
    transcript_path = tmp_dir / "transcript.txt"

    _clear_directory(tmp_dir)
    frames_dir.mkdir(parents=True, exist_ok=True)

    videos, direct_images = _download_media(
        clean_url, repo_root, tmp_dir, frames_dir, ffmpeg_exe, cookies_file=cookies_file
    )

    if direct_images and not videos:
        transcript = (
            f"Source URL: {clean_url}\n"
            f"Media Type: image post ({len(direct_images)} image(s))\n\n"
            f"[Image post - no audio track detected in video]\n"
        )
        transcript_path.write_text(transcript, encoding="utf-8")
        return direct_images, transcript_path, transcript

    frames: list[Path] = []
    for idx, vid in enumerate(videos, start=1):
        prefix = "frame" if len(videos) == 1 else f"clip{idx:02d}_frame"
        frames.extend(_extract_frames_from_video(ffmpeg_exe, vid, frames_dir, fps, prefix=prefix))
    frames.sort(key=lambda p: _natural_key(p.name))

    # Transcribe primary video clip (or first clip containing an audio track)
    transcript_chunks: list[str] = []
    for idx, vid in enumerate(videos, start=1):
        clip_audio = audio_path if len(videos) == 1 else tmp_dir / f"audio_{idx:02d}.wav"
        has_audio = _extract_audio(ffmpeg_exe, vid, clip_audio)
        chunk = _transcribe_audio(clip_audio, model_name, clean_url, has_audio)
        if len(videos) == 1:
            transcript_chunks.append(chunk)
        else:
            transcript_chunks.append(f"--- Clip {idx} ({vid.name}) ---\n{chunk}")
    transcript = "\n".join(transcript_chunks)
    transcript_path.write_text(transcript, encoding="utf-8")

    return frames, transcript_path, transcript


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(
        description="Fetch an Instagram Reel or post, extract 1 fps frames, and transcribe audio."
    )
    parser.add_argument("url", help="Instagram Reel or post URL")
    parser.add_argument(
        "--fps",
        type=float,
        default=1.0,
        help="Frame extraction rate in frames per second (default: 1.0)",
    )
    parser.add_argument(
        "--model",
        default="base",
        help="faster-whisper model size (default: base)",
    )
    parser.add_argument(
        "--cookies",
        default=None,
        help="Optional Netscape cookies.txt file path (auto-uses .agent/cookies.txt if present)",
    )
    args = parser.parse_args(argv)

    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

    try:
        frames, transcript_path, transcript = inspect_reel(
            args.url, fps=args.fps, model_name=args.model, cookies_file=args.cookies
        )
    except Exception as exc:
        print(f"[fetch_reel] ERROR: {exc}", file=sys.stderr)
        return 1

    print("\n=== EXTRACTED FRAMES ===")
    if frames:
        for frame in frames:
            print(str(frame))
    else:
        print("(none)")

    print(f"\n=== TRANSCRIPT ({transcript_path}) ===")
    print(transcript, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
