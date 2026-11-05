"""
core/langchain_agents.py - Backward Compatibility Wrapper for Unified Agents.

All agents in Aero now feature BOTH high-performance asynchronous token streaming
AND the LangChain framework with InMemoryChatMessageHistory and MCP tool binding.
"""

from core.unified_agents import (
    NovaUnifiedAgent as NovaLangChainAgent,
    SentinelUnifiedAgent as SentinelLangChainAgent,
    PulseUnifiedAgent as PulseLangChainAgent,
    nova_agent,
    sentinel_agent,
    pulse_agent,
    get_unified_chat_model as get_langchain_chat_model,
)

__all__ = [
    "NovaLangChainAgent",
    "SentinelLangChainAgent",
    "PulseLangChainAgent",
    "nova_agent",
    "sentinel_agent",
    "pulse_agent",
    "get_langchain_chat_model",
]
