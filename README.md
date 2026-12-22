<div align="center">

# AERO OS

**Voice-First Windows 11 AI Assistant & Skydive Computer-Use OS Agent**

*Translucent Dynamic Island HUD · Cosmic Galaxy Core · ~60 ms Offline Piper Miss Minutes / Jarvis / Ultron Voice · Freefall Real-Time Speculative Audio + Screen Ring · Groq-Primary Tool Calling · Windows UIAutomation · FastAPI / LangChain / MCP Multi-Agent Backend*

[![CI](https://github.com/notASIMO/Aero/actions/workflows/ci.yml/badge.svg)](https://github.com/notASIMO/Aero/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Windows 11](https://img.shields.io/badge/Platform-Windows%2011-0078D4?logo=windows11&logoColor=white)](#requirements)
[![License: MIT](https://img.shields.io/badge/License-MIT-10B981.svg)](LICENSE)

</div>

---

## About

**Aero OS** is a desktop AI executive and computer-use agent built specifically for Windows 11. It pairs an always-accessible, translucent **Dynamic Island** overlay (`pywebview` + Win32) with a cosmic **Galaxy War Room** command deck, a Freefall-inspired real-time pipeline (`FrameRing`, `ChangeGate`, speculative `EarlyTranscriber`, non-blocking async speech, generic UIA/Vision element grounding), local offline neural text-to-speech led by **Miss Minutes** (plus **Jarvis**, **Ultron**, and **Edge** personas via Piper ONNX) with natural human spoken-text normalization, and a Groq-or-Gemini **Skydive visual computer-use engine**.

### Key Highlights

- **iQOO / Apple-Style Dynamic Island + Cosmic Galaxy Cockpit War Room (`main.py`, `ui.html`)**:
  - Sits unobtrusively at the top bezel across Windows 11 virtual desktops (`WS_EX_TOOLWINDOW`), surfacing live Windows SMTC media controls (`Playing = 4` / `Paused = 5`) with **album art thumbnails and song-adaptive palette extraction** (`--song-c1` / `--song-c2`), active speech transcripts, countdown timers, and toast notifications.
  - Supports adjustable **glass translucency**, click-through **Ghost Mode (`Alt+G` / `WS_EX_TRANSPARENT`)**, pill dragging (`move_island`), hover **"Talk or type"** quick input (`420×164`), instant typing focus (`Alt+T` global, `Ctrl+K` / `/` in-window), interactive microphone switcher (`#micchip`), and an expandable **fullscreen Cosmic Galaxy War Room** featuring a 3D WebGL spiral galaxy sphere & holographic base rings, non-jumping sticky scrollback, Markdown + code copy blocks, and collapsible tool-trace cards.
- **Freefall-Speed Real-Time Voice Pipeline & Miss Minutes Persona (`voice_engine.py`, `freefall_rt.py`, `main.py`)**:
  - Smart microphone selection (prefers high-bandwidth array/USB mics like Intel Smart Sound over low-bitrate Bluetooth Hands-Free SCO profiles, with `AERO_MIC_INDEX` / `set_mic_device`), percentile-safe AGC PCM conditioning, adaptive-noise-floor VAD with 450 ms pre-roll & 390 ms snappy release, **speculative `EarlyTranscriber`** starting Whisper during natural speech pauses, continuous speaker barge-in, prompt-free Groq Whisper STT (`whisper-large-v3-turbo` → `whisper-large-v3` on HTTP 429 → Gemini/Google fallback), and non-blocking speech output so follow-up commands execute immediately while speaking.
  - **Offline Piper ONNX Synthesis & Human Spoken Normalizer**: Streams PCM directly through `sounddevice` with **Miss Minutes** (`en_US-amy-medium.onnx` + warm expressive TVA DSP), **Jarvis** (`en_GB-jarvis-high.onnx`), and **Ultron** (`en_US-ryan-low.onnx` + stateful baritone comb DSP), converting raw URLs, paths, hotkeys, underscores, and screen dumps into natural conversational speech via `humanize_for_speech()`.
- **Groq SSE Streaming Brain & Freefall/Skydive Computer-Use (`brain.py`, `computer_use.py`, `freefall_rt.py`)**:
  - Dynamically discovers active models via Groq `/models`, streams Groq chat tokens via SSE, quarantines 404/429 models, strips leaked `<think>` / `(Note: ...)` artifacts, waits generically for active UIA editable focus (`ensure_active_editable_focus`) before typing across arbitrary apps/sites, and falls back cleanly to Gemini (`gemini-3.8-flash`) only when Groq fails or hits rate limits.
  - **`skydive_act` + `FrameRing`**: Continuous background screen-ring (`0 ms` fresh frames) + accessibility-tree + **Groq or Gemini multimodal vision** loop (`gemini-2.5-computer-use-preview-10-2025` / `meta-llama/llama-4-scout-17b-16e-instruct`), virtual-screen 0–999 coordinate denormalization, Win32 `SendInput` (`OUR_TAG = 0x05C7D1FE`), Aero window click exclusion, 2.5 s/6 px click deduplication, unnamed password-field detection, destructive confirmation gates, and `Esc` kill-switch abort.
- **Deterministic Windows UIAutomation & Self-Healing Bridges (`tools.py`, `overlay.py`)**:
  - Brave/Chrome tab inspection (`[TAB_TRACE]` diagnostics + URL launch deduplication so commands never spawn runaway duplicate tabs), Spotify & YouTube playback/selection, multi-monitor DWM-aware **window tiling (`arrange_windows`)**, click-through on-screen guidance beams (`overlay.py`), persistent notes, talking timers, file search, **VS Code Antigravity Bridge** (strictly targeting `antigravity.*` and `agy.exe`, never GitHub Copilot), and **Brave Gemini Neon** clipboard-verified handoff.
- **Async Hybrid Multi-Agent FastAPI + LangChain + MCP Core (`core/`)**:
  - Coordinates six specialized agents (**AERO**, **ATLAS**, **NOVA**, **SENTINEL**, **PULSE**, **VIBE**) over Server-Sent Events (`/stream`, `/chat/stream`), WebSockets (`/ws`), and 15 native MCP tools (`core/mcp_bridge.py`).

---

## Architecture

```mermaid
flowchart LR
    Mic["16 kHz Mic + Adaptive VAD\n(Pre-roll + Barge-in)"] --> STT["Groq Whisper STT\n(429 Rotation + Echo Filter)"]
    Type["Dynamic Island / War Room\n('Talk or type' + Global Hotkeys)"] --> Brain
    STT --> Brain["AERO Brain (brain.py)\nGroq Native Tools -> Gemini Failover"]

    Brain -->|UI & OS Tools| Tools["tools.py + overlay.py\n(UIA, SMTC, Window Tiling, TAB_TRACE)"]
    Brain -->|Complex Visual Workflows| Skydive["computer_use.py (Skydive)\n(0-999 Grid + Safety Gates + Esc Abort)"]
    Brain -->|IDE Self-Heal| Anti["VS Code aero-bridge / agy.exe\n(Antigravity Only)"]
    Brain -->|Spoken Reply| TTS["voice_engine.py\n(Local Piper Jarvis/Ultron PCM)"]

    FastAPI["core_agent.py + core/server_app.py\n(FastAPI SSE/WS + LangChain + 15 MCP Tools)"] -.-> Tools
```

---

## Agent Network

| Call-Sign | Role | Domain |
| --- | --- | --- |
| **AERO** | Voice Router & Executive | Global hotkeys, VAD wake/live loop, voice/text dispatch, timers |
| **ATLAS** | LLM & System Reasoning | Model registry failover, notes, response synthesis, architecture eval |
| **NOVA** | IDE & Self-Healing | VS Code Antigravity WebSocket bridge, `agy.exe` self-heal, workspace file I/O |
| **SENTINEL** | SecOps & Diagnostics | Guarded PowerShell execution, `git_audit`, file search, system telemetry |
| **PULSE** | Vision, DOM & Web | Brave UIA clicking, YouTube/Gemini Neon automation, screen vision & Skydive guides |
| **VIBE** | Media & OS Windowing | Spotify playback, Win11 SMTC media control, virtual desktops, `arrange_windows` tiling |

---

## Quickstart

### Requirements
- **Windows 11** (uses Win32 APIs, DWM, WinRT SMTC, and UIAutomation)
- **Python 3.11+** (tested on Python 3.12)
- **Brave Browser** (optional, for automated YouTube/Spotify/Gemini Neon tab control)
- **FFmpeg** (only required if using `.agent/scripts/fetch_reel.py` reel inspection utilities)

### 1. Clone & Install
```powershell
git clone https://github.com/notASIMO/Aero.git
cd Aero
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Configure API Keys
Copy `.env.example` to `.env` and add your **Groq API key**:
```powershell
copy .env.example .env
```
Edit `.env`:
```dotenv
GROQ_API_KEY=gsk_...
# Optional: enables Skydive visual computer-use, screen vision fallback, and Gemini failover
GEMINI_API_KEY=
```
> **Note on API Quotas**: Chat and Whisper STT always prioritize **Groq** first, and **Piper TTS** runs completely offline (`0` tokens). `GEMINI_API_KEY` (Google AI Studio API quota, separate from consumer Google AI Pro chat) is only used for `screen_vision`, `skydive_act`, or last-resort failover when Groq models are unavailable.

### 3. Download Offline Jarvis / Ultron Voices
```powershell
python scripts/download_voices.py
```
Downloads `en_GB-jarvis-high.onnx` (~63 MB) and `en_US-ryan-low.onnx` (~63 MB) into `.tts_cache/` (gitignored).

### 4. Launch Aero
```powershell
# Start the Dynamic Island + War Room HUD directly
python main.py

# Or start directly in live hands-free mode
python main.py --live

# Background Alt+A cold-start watchdog (spawns main.py --live on hotkey)
pythonw launcher_daemon.py

# Standalone FastAPI + MCP multi-agent server (http://127.0.0.1:8765)
python core_agent.py
```

---

## Global Hotkeys

| Hotkey | Action |
| --- | --- |
| `Alt + A` | Activate **Live Listening** mode (or launch Aero if watchdog is running) |
| `Alt + T` | Focus **Quick Type** input (`hov-cmd` hover bar or War Room composer) without clicking |
| `Alt + S` | Switch to **Standby** passive wake-word listening (`"Hey Aero"` / `"Jarvis"`) |
| `Alt + G` | Toggle **Ghost Click-Through Mode** (`WS_EX_TRANSPARENT` + 48% translucent pill) |
| `Alt + Q` | Hard-kill Aero and release audio streams immediately |

---

## VS Code Antigravity Bridge (`extensions/aero-bridge`)

Aero pairs with a local-loopback (`127.0.0.1` on ports `8766` / `8765`) VS Code extension ([extensions/aero-bridge/extension.js](extensions/aero-bridge/extension.js)) that strictly targets **Google Antigravity** commands (`antigravity.panel.focus`, `antigravity.toggleChatFocus`, `antigravity.addFileToChat`, `antigravity.insertSnippet`, `antigravity.startNewConversation`) rather than GitHub Copilot. Direct command execution is restricted to an explicit safe prefix allowlist.

---

## Safety & Security Guardrails

- **Skydive Safety Gate**: Normalizes UI labels (Unicode NFKC, invisible-char & separator stripping) to detect risky verbs (`submit`, `delete`, `pay`, `send`, `uninstall`, destructive shell commands) and requires user confirmation—even on composite `"Cancel ... and delete ..."` controls or unnamed `IsPassword` fields.
- **No Blind Coordinate Guessing**: Windows UIAutomation patterns (`Invoke`, `DoDefaultAction`) and live control rects are preferred cleanly; `tools.py` contains zero hardcoded screen ratios.
- **MCP Sandbox Guards**: `core/mcp_bridge.py` enforces workspace containment (`BASE_DIR` `commonpath` checks) on file reads/writes and blocks destructive PowerShell patterns before execution.
- **No Secrets in VCS**: `.env`, runtime `*.log` files, `hud_profile/`, `.tts_cache/`, `*.zip`, and `*.patch` artifacts are excluded in `.gitignore`.

---

## Testing

Run the full offline-safe unit & integration suite (all external LLM/IDE/hardware hooks mocked safely in CI):
```powershell
python -m pytest tests -v
```

Targeted diagnostics on live Brave UIA DOM elements (Windows):
```powershell
python tools.py --diag youtube
python tools.py --diag spotify
```

---

## Repository Structure

```text
Aero/
├── main.py                     # Win32 Dynamic Island overlay, SMTC polling, VAD/STT pipeline, WebView2 API
├── ui.html                     # Song-adaptive Dynamic Island hover card + Fullscreen Obsidian Spatial War Room HUD
├── brain.py                    # Groq-primary native tool dispatcher, Gemini failover, sanitizer, STT bans
├── computer_use.py             # Skydive/Freefall continuous screen-action engine & safety gates
├── voice_engine.py             # Streaming Piper ONNX (Jarvis/Ultron DSP), edge-tts, WinRT & PowerShell TTS
├── tools.py                    # Windows UIA, Spotify/YouTube [TAB_TRACE], DWM window tiling, Antigravity/Gemini
├── overlay.py                  # Click-through visual guidance highlight beams & step cards
├── launcher_daemon.py          # Background hotkey watchdog (Alt+A IPC launcher)
├── core_agent.py               # Standalone FastAPI async multi-agent runner
├── core/
│   ├── server_app.py           # FastAPI /stream (SSE), /ws (WebSocket), /state, /deploy endpoints
│   ├── unified_agents.py       # 6-agent LangChain memory + async token streaming implementations
│   ├── mcp_bridge.py           # 15-tool in-process MCP server & path-safe executors
│   └── async_llm.py            # Async streaming httpx client across event loops
├── extensions/aero-bridge/     # Loopback VS Code extension strictly targeting Antigravity commands
├── scripts/download_voices.py  # Helper to fetch offline Piper Jarvis & Ultron ONNX voices
├── tests/                      # Automated pytest suite (98 tests across desktop UI, brain, tools, Skydive, MCP)
├── requirements.txt            # Python runtime and test dependencies
└── .env.example                # Environment variable template
```

---

## License

Released under the [MIT License](LICENSE).
