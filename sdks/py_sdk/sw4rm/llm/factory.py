"""Factory for creating LLM clients.

Provides a simple way to create the appropriate LLM client based on
environment configuration or explicit parameters.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

from sw4rm.llm.client import LLMClient

logger = logging.getLogger(__name__)

_warned_about_mock = False


def _warn_about_mock() -> None:
    """Say once that nobody chose a provider, so that canned text is no surprise."""
    global _warned_about_mock
    if not _warned_about_mock:
        _warned_about_mock = True
        logger.warning(
            "No LLM provider chosen: using the mock client, which returns canned text. "
            "Set LLM_CLIENT_TYPE or pass client_type."
        )


def create_llm_client(
    *,
    client_type: Optional[str] = None,
    model: Optional[str] = None,
    **kwargs: Any,
) -> LLMClient:
    """Create an LLM client based on environment or explicit type.

    This factory function creates the appropriate LLM client based on:
    1. Explicit client_type parameter
    2. LLM_CLIENT_TYPE environment variable
    3. Default to "mock", which answers with canned text. A warning says so.

    Environment variables:
        LLM_CLIENT_TYPE: "claude_sdk", "groq", "anthropic", or "mock" (default: "mock")
        LLM_DEFAULT_MODEL: Model to use, also in place of ``model``

    Args:
        client_type: Override client type ("claude_sdk", "groq", "anthropic", or "mock").
        model: Default model. Without it the client uses its own default. The
            Claude clients also accept "sonnet", "opus" and "haiku".
        **kwargs: Additional arguments for client constructor.

    Returns:
        LLMClient instance.

    Raises:
        ValueError: If invalid client_type is specified.
        LLMError: If client initialization fails.

    Example:
        ```python
        from sw4rm.llm import create_llm_client

        # From LLM_CLIENT_TYPE (canned answers if it is not set)
        client = create_llm_client()

        # Explicit Claude SDK with opus model
        client = create_llm_client(client_type="claude_sdk", model="opus")

        # Mock client for testing
        client = create_llm_client(client_type="mock")

        # Use environment variable
        # export LLM_CLIENT_TYPE=mock
        client = create_llm_client()  # Creates MockLLMClient
        ```
    """
    client_type = client_type or os.getenv("LLM_CLIENT_TYPE")
    if not client_type:
        client_type = "mock"
        _warn_about_mock()
    client_type = client_type.lower()

    model = os.getenv("LLM_DEFAULT_MODEL") or model
    if model:
        kwargs["default_model"] = model

    # Create appropriate client
    if client_type == "mock":
        from sw4rm.llm.mock import MockLLMClient

        logger.info("Creating Mock LLM client")
        return MockLLMClient(**kwargs)

    elif client_type == "claude_sdk":
        from sw4rm.llm.claude_sdk import ClaudeSDKClient

        logger.info("Creating Claude SDK client (uses subscription auth)")
        return ClaudeSDKClient(**kwargs)

    elif client_type == "groq":
        from sw4rm.llm.groq import GroqClient

        logger.info("Creating Groq LLM client")
        return GroqClient(**kwargs)

    elif client_type == "anthropic":
        from sw4rm.llm.anthropic import AnthropicClient

        logger.info("Creating Anthropic LLM client")
        return AnthropicClient(**kwargs)

    else:
        raise ValueError(
            f"Unknown LLM client type: {client_type}. "
            f"Valid types: 'claude_sdk', 'groq', 'anthropic', 'mock'"
        )
