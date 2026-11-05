"""
core_agent.py - Aero OS Master Asynchronous Multi-Agent Engine.

Architecture:
- High-performance FastAPI backend with uvicorn server.
- Asynchronous LLM client with real-time token streaming.
- SSE (/stream) and WebSocket (/ws) async generator pushing tokens immediately to front-end.
- Hybrid Agent Network (50% Async Backend / 50% LangChain):
    * Async Backend: AERO (CEO), ATLAS (CTO), VIBE (Media & OS)
    * LangChain Framework: NOVA (VP Eng), SENTINEL (SecOps), PULSE (Vision/Research)
      leveraging built-in InMemoryChatMessageHistory and MCP Server capabilities.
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
from core.async_agents import aero_agent, atlas_agent, vibe_agent
from core.langchain_agents import nova_agent, sentinel_agent, pulse_agent
from core.mcp_bridge import default_mcp_server, default_mcp_client

pyautogui.FAILSAFE = False
WAKE_WORDS = ["aero", "arrow", "asimo", "hey aero", "ok aero", "jarvis"]
WAKE_HOTKEY = "shift+alt+space"
HOTKEY_FALLBACK = "alt+space"

# Initialize Speech & Audio
recognizer = sr.Recognizer()
try:
    if not pygame.mixer.get_init():
        pygame.mixer.init()
except Exception:
    pass

async def speak_streamed(text: str):
    """Speaks text using edge_tts with barge-in support."""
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
                if keyboard.is_pressed("space") or keyboard.is_pressed(WAKE_HOTKEY):
                    pygame.mixer.music.stop()
                    break
                await asyncio.sleep(0.03)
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
    """Captures voice input from the microphone."""
    try:
        with sr.Microphone() as source:
            recognizer.adjust_for_ambient_noise(source, duration=0.2)
            audio = recognizer.listen(source, timeout=3, phrase_limit=12)
            return recognizer.recognize_google(audio).lower()
    except Exception:
        return None

async def handle_directive(prompt: str):
    """
    Executes a directive across the hybrid multi-agent network,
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
    log_bus("SYSTEM", f"Hybrid Network: 3 Async Backend Agents | 3 LangChain MCP Agents.")

    # Start FastAPI server in background thread
    server_thread = threading.Thread(target=start_fastapi_server, daemon=True)
    server_thread.start()
    await asyncio.sleep(0.8)

    # Automatically launch Command Deck in user browser
    try:
        webbrowser.open(f"http://127.0.0.1:{SERVER_PORT}")
    except Exception:
        pass

    # Global Hotkey Flags
    wake_triggered = [False]

    def on_hotkey():
        wake_triggered[0] = True

    try:
        keyboard.add_hotkey(WAKE_HOTKEY, on_hotkey)
        keyboard.add_hotkey(HOTKEY_FALLBACK, on_hotkey)
    except Exception:
        pass

    log_bus("AERO", f"Hotkeys registered ({WAKE_HOTKEY.upper()} / {HOTKEY_FALLBACK.upper()}).")

    while True:
        await asyncio.sleep(0.05)

        # 1. Hotkey voice trigger
        if wake_triggered[0]:
            wake_triggered[0] = False
            await speak_streamed("Aero online. Speak your directive, sir.")
            heard = await asyncio.to_thread(listen_mic_sync)
            if heard:
                await handle_directive(heard)

if __name__ == "__main__":
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        sys.exit(0)
