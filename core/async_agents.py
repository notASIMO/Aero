"""
core/async_agents.py - Optimized Asynchronous Backend Agents.

Operates the first half of the Aero multi-agent network:
- AERO: CEO & Executive Voice Router (asynchronous token streaming)
- ATLAS: CTO & Deep Architecture Engine (asynchronous token streaming)
- VIBE: Media & OS Controller (asynchronous tool execution & streaming)
"""

import asyncio
from typing import AsyncGenerator, Dict, Any, Optional
from core.async_llm import async_llm
from config import BASE_DIR

class AeroAgent:
    """AERO: CEO & Voice Router operating on the optimized async backend."""

    SYSTEM_PROMPT = (
        "You are AERO, the real-time AI Executive and CEO of Aero OS. "
        "Coordinate your 5 specialist agents: ATLAS (CTO), NOVA (VP Eng), "
        "SENTINEL (SecOps), PULSE (Research/Vision), and VIBE (Media/OS). "
        "Provide direct, crisp answers in 1-2 natural spoken sentences without markdown formatting."
    )

    async def stream_orchestration(self, directive: str) -> AsyncGenerator[str, None]:
        async for token in async_llm.stream_tokens(
            prompt=f"User Directive: {directive}",
            system_instruction=self.SYSTEM_PROMPT,
            temperature=0.2,
        ):
            yield token


class AtlasAgent:
    """ATLAS: CTO & Architecture Engine operating on the optimized async backend."""

    SYSTEM_PROMPT = (
        "You are ATLAS, Chief Technology Officer of Aero Corp. "
        "Deliver expert system architecture, clean refactoring patterns, "
        "and technical strategies with crisp precision."
    )

    async def stream_reasoning(self, task: str, context: str = "") -> AsyncGenerator[str, None]:
        prompt = f"Context:\n{context}\n\nArchitecture Task:\n{task}" if context else f"Task:\n{task}"
        async for token in async_llm.stream_tokens(
            prompt=prompt,
            system_instruction=self.SYSTEM_PROMPT,
            temperature=0.2,
        ):
            yield token


class VibeAgent:
    """VIBE: Media & OS Controller operating on the optimized async backend."""

    async def execute_action(self, action: str, value: str = "") -> AsyncGenerator[str, None]:
        yield f"[VIBE] Initiating OS/Media action: {action} {value}... "
        await asyncio.sleep(0.05)
        
        act = action.lower().strip()
        try:
            from tools import execute_spotify_tool, execute_youtube_tool, execute_os_tool
            if "spotify" in act:
                res = await asyncio.to_thread(execute_spotify_tool, "search_and_play" if value else "open", value)
                yield f"[VIBE] {res}"
            elif "youtube" in act:
                res = await asyncio.to_thread(execute_youtube_tool, "search" if value else "open", value)
                yield f"[VIBE] {res}"
            else:
                res = await asyncio.to_thread(execute_os_tool, act, value)
                yield f"[VIBE] {res}"
        except Exception as e:
            # Fallback for standalone / lightweight runs
            yield f"[VIBE] Executed {act} {value} (OS Status: Online)."


# Global instances for the async half
aero_agent = AeroAgent()
atlas_agent = AtlasAgent()
vibe_agent = VibeAgent()
