"""
core_agent.py - Aero OS Master Asynchronous Multi-Agent Engine.

Architecture:
- High-performance FastAPI backend with uvicorn server.
- Asynchronous LLM client with real-time token streaming.
- SSE (/stream) and WebSocket (/ws) async generator pushing tokens immediately to front-end.
- Unified 6-Agent Network (Async Streaming + LangChain MCP Memory):
    * AERO (CEO & Voice Router)
    * ATLAS (CTO & Deep Architecture)
    * NOVA (VP Eng, Files & VS Code)
    * SENTINEL (SecOps, QA & Git)
    * PULSE (Vision & Web Intelligence)
    * VIBE (Media & Windows OS Automation)
- Instant global hotkeys (Alt+A Live, Alt+S Standby, Alt+Q Hard Kill).
- Real-time voice recognition and speech synthesis with barge-in interruption.
"""

import os
import sys
import time
import json
import asyncio
import threading
import subprocess
import webbrowser
from datetime import datetime
from typing import Optional, List, Dict, Any

import uvicorn
import pyaudio
import keyboard
import pyautogui
import pyperclip
import speech_recognition as sr
import edge_tts
import pygame

from config import BASE_DIR, SERVER_PORT, GROQ_API_KEY, GEMINI_API_KEY, CREATE_NO_WINDOW
from core.server_app import (
    app, app_state, log_bus, set_agent_state, broadcast_event, orchestrate_directive_stream
)
from core.async_llm import async_llm
from core.unified_agents import (
    aero_agent,
    atlas_agent,
    nova_agent,
    sentinel_agent,
    pulse_agent,
    vibe_agent,
)
from core.mcp_bridge import default_mcp_server, default_mcp_client

pyautogui.FAILSAFE = False

# Global Wake Words & Hotkeys
WAKE_WORDS = ["aero", "arrow", "asimo", "hey aero", "ok aero", "jarvis"]
HOTKEY_LIVE = "alt+a"
HOTKEY_STANDBY = "alt+s"
HOTKEY_QUIT = "alt+q"
HOTKEY_ALIASES = ["alt+space", "shift+alt+space"]

# Initialize Audio & Speech
recognizer = sr.Recognizer()
try:
    if not pygame.mixer.get_init():
        pygame.mixer.init()
except Exception:
    pass


def play_ui_chime(high: bool = True):
    """Plays an instant audio chime for sensory feedback."""
    try:
        import winsound
        winsound.Beep(988 if high else 523, 70)
    except Exception:
        pass


async def speak_streamed(text: str):
    """Speaks text using edge_tts with instant barge-in support."""
    if not text:
        return
    clean = text.replace("*", "").replace("#", "").replace("`", "").strip()
    log_bus("AERO", clean)
    set_agent_state("AERO", "SPEAKING", clean[:35])

    out_file = os.path.join(BASE_DIR, f"tts_{int(time.time()*1000)}.mp3")
    try:
        comm = edge_tts.Communicate(clean, "en-US-ChristopherNeural", rate="+24%")
        await comm.save(out_file)
        if os.path.exists(out_file):
            pygame.mixer.music.load(out_file)
            pygame.mixer.music.play()
            while pygame.mixer.music.get_busy():
                # Barge-in: Escape or Alt+S halts speech immediately
                if keyboard.is_pressed("escape") or (keyboard.is_pressed("alt") and keyboard.is_pressed("s")):
                    pygame.mixer.music.stop()
                    break
                await asyncio.sleep(0.02)
            pygame.mixer.music.unload()
    except Exception as e:
        log_bus("AERO", f"TTS Notice: {e}")
    finally:
        set_agent_state("AERO", "ONLINE", "Ready")
        try:
            if os.path.exists(out_file):
                os.remove(out_file)
        except Exception:
            pass


def listen_mic_sync() -> Optional[str]:
    """Captures voice input from the microphone with robust timeout handling."""
    try:
        with sr.Microphone() as source:
            recognizer.adjust_for_ambient_noise(source, duration=0.25)
            # High chime to notify user mic is listening
            play_ui_chime(high=True)
            audio = recognizer.listen(source, timeout=6.0, phrase_time_limit=14.0)
            text = recognizer.recognize_google(audio).lower()
            log_bus("MIC", f"Captured voice directive: '{text}'")
            return text
    except sr.WaitTimeoutError:
        log_bus("MIC", "Mic timeout: No speech detected within window.")
        return None
    except sr.UnknownValueError:
        log_bus("MIC", "Mic notice: Audio was not clear enough to transcribe.")
        return None
    except Exception as e:
        log_bus("MIC", f"Microphone error: {e}")
        return None


async def handle_directive(prompt: str):
    """
    Executes a directive across the unified multi-agent network,
    streaming tokens directly to WebSockets and SSE, then speaking response.
    """
    reply_tokens = []
    async for event in orchestrate_directive_stream(prompt):
        await broadcast_event(event)
        if event.get("type") == "token":
            reply_tokens.append(event.get("token", ""))
        elif event.get("type") == "done":
            reply = event.get("reply", "")
            if reply:
                await speak_streamed(reply)
                return

    if reply_tokens:
        full_text = "".join(reply_tokens).strip()
        await speak_streamed(full_text)


def start_fastapi_server():
    """Runs uvicorn server in a dedicated background daemon thread."""
    config = uvicorn.Config(
        app=app,
        host="127.0.0.1",
        port=SERVER_PORT,
        log_level="error",
        loop="asyncio"
    )
    server = uvicorn.Server(config)
    server.run()


async def main_loop():
    log_bus("SYSTEM", f"Aero OS Asynchronous Engine Online. War Room port: {SERVER_PORT}.")
    log_bus("SYSTEM", "Unified Multi-Agent Network: 6 Agents (Async Streaming + LangChain MCP).")

    # Start FastAPI server in background thread
    server_thread = threading.Thread(target=start_fastapi_server, daemon=True)
    server_thread.start()
    await asyncio.sleep(0.8)

    # Automatically launch Command Deck in user browser
    try:
        webbrowser.open(f"http://127.0.0.1:{SERVER_PORT}")
    except Exception:
        pass

    # Wake Event Flag
    wake_event = asyncio.Event()

    def trigger_live():
        play_ui_chime(high=True)
        set_agent_state("AERO", "LISTENING", "Alt+A activated - Listening...")
        log_bus("SYSTEM", "Alt+A Live Trigger: Listening for directive...")
        wake_event.set()

    def trigger_standby():
        play_ui_chime(high=False)
        set_agent_state("AERO", "ONLINE", "Standby mode")
        log_bus("SYSTEM", "Alt+S: Standby mode active.")

    def trigger_quit():
        log_bus("SYSTEM", "Alt+Q: Hard kill received. Exiting Aero OS.")
        try:
            pygame.mixer.quit()
        except Exception:
            pass
        os._exit(0)

    # 1. Register with keyboard library
    for hk in (HOTKEY_LIVE, *HOTKEY_ALIASES):
        try:
            keyboard.add_hotkey(hk, trigger_live)
        except Exception:
            pass
    try:
        keyboard.add_hotkey(HOTKEY_STANDBY, trigger_standby)
        keyboard.add_hotkey(HOTKEY_QUIT, trigger_quit)
    except Exception:
        pass

    # 2. Resilient low-level Win32 GetAsyncKeyState background poller
    # Guarantees Alt+A works globally across Windows regardless of focused app or permissions
    if sys.platform == "win32":
        import ctypes
        def _poll_win32_hotkeys():
            u = ctypes.windll.user32
            down = lambda vk: bool(u.GetAsyncKeyState(vk) & 0x8000)
            prev = {"a": False, "s": False, "space": False}
            while True:
                try:
                    alt_down = down(0x12) or down(0xA4) or down(0xA5)
                    if alt_down:
                        if down(0x51):  # Alt+Q
                            trigger_quit()
                        cur_a = down(0x41)  # 'A'
                        if cur_a and not prev["a"]:
                            trigger_live()
                        prev["a"] = cur_a

                        cur_s = down(0x53)  # 'S'
                        if cur_s and not prev["s"]:
                            trigger_standby()
                        prev["s"] = cur_s

                        cur_sp = down(0x20)  # Space
                        if cur_sp and not prev["space"]:
                            trigger_live()
                        prev["space"] = cur_sp
                    else:
                        prev["a"] = prev["s"] = prev["space"] = False
                except Exception:
                    pass
                time.sleep(0.02)

        threading.Thread(target=_poll_win32_hotkeys, daemon=True).start()

    log_bus("AERO", "Global hotkeys active: [ALT+A] Live Listen | [ALT+S] Standby | [ALT+Q] Quit")

    while True:
        # Wait for hotkey activation
        await wake_event.wait()
        wake_event.clear()

        # Capture voice directive
        heard = await asyncio.to_thread(listen_mic_sync)
        if heard:
            set_agent_state("AERO", "PLANNING", heard[:40])
            await handle_directive(heard)
        else:
            set_agent_state("AERO", "ONLINE", "Ready")


if __name__ == "__main__":
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        sys.exit(0)
