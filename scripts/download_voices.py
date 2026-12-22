"""Download offline Piper ONNX voices (Miss Minutes, Jarvis + Ultron) into `.tts_cache/`."""

from __future__ import annotations

import os
from huggingface_hub import hf_hub_download

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(BASE_DIR, ".tts_cache")

VOICES = (
    ("rhasspy/piper-voices", "en/en_US/amy/medium/en_US-amy-medium.onnx"),
    ("rhasspy/piper-voices", "en/en_US/amy/medium/en_US-amy-medium.onnx.json"),
    ("vishalrao8/piper-jarvis-high", "en_GB-jarvis-high.onnx"),
    ("vishalrao8/piper-jarvis-high", "en_GB-jarvis-high.onnx.json"),
    ("rhasspy/piper-voices", "en/en_US/ryan/low/en_US-ryan-low.onnx"),
    ("rhasspy/piper-voices", "en/en_US/ryan/low/en_US-ryan-low.onnx.json"),
)


def main() -> None:
    os.makedirs(CACHE_DIR, exist_ok=True)
    for repo_id, filename in VOICES:
        print(f"Downloading {repo_id} :: {filename} ...")
        path = hf_hub_download(repo_id=repo_id, filename=filename, local_dir=CACHE_DIR)
        print(f"  -> saved to {path}")
    print("Offline Piper Miss Minutes, Jarvis & Ultron voices are ready in .tts_cache/.")


if __name__ == "__main__":
    main()
