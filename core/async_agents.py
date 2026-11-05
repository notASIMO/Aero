"""
core/async_agents.py - Backward Compatibility Wrapper for Unified Agents.

All agents in Aero now feature BOTH high-performance asynchronous token streaming
AND the LangChain framework with InMemoryChatMessageHistory and MCP tool binding.
"""

from core.unified_agents import (
    AeroUnifiedAgent as AeroAgent,
    AtlasUnifiedAgent as AtlasAgent,
    VibeUnifiedAgent as VibeAgent,
    aero_agent,
    atlas_agent,
    vibe_agent,
)

__all__ = ["AeroAgent", "AtlasAgent", "VibeAgent", "aero_agent", "atlas_agent", "vibe_agent"]
