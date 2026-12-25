"""Anthropic LLM client for SW4RM agents.

Thin wrapper around the Anthropic SDK. Handles system-message normalization
(Anthropic uses a top-level ``system`` param, not an in-band system message).

Credentials (in order):
    1. api_key constructor parameter
    2. ANTHROPIC_API_KEY environment variable
    3. ~/.anthropic file
"""

import os
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from sw4rm.llm._provider import ProviderClient, http_client
from sw4rm.llm.client import (
    _DEFAULT_MAX_TOKENS,
    LLMAuthenticationError,
    LLMError,
    LLMResponse,
)

DEFAULT_MODEL = "claude-sonnet-5-6"

#: Short names accepted wherever a model is expected.
_MODEL_ALIASES = {
    "sonnet": DEFAULT_MODEL,
    "opus": "claude-opus-5-6",
    "haiku": "claude-haiku-5-5",
}


class AnthropicClient(ProviderClient):
    """LLM client for Anthropic Claude API.

    Credentials resolved from (in order):
        1. ``api_key`` constructor parameter
        2. ``ANTHROPIC_API_KEY`` environment variable
        3. ``~/.anthropic`` file (plain text, one line)

    Environment variables:
        ANTHROPIC_API_KEY: API key override
        ANTHROPIC_DEFAULT_MODEL: Default model override
        ANTHROPIC_BASE_URL: Another address for the API, such as a test server

    ``timeout`` is in seconds. It limits a whole ``query()``, retries included,
    and in ``stream_query()`` each wait for the next event. Redirects are refused.
    """

    provider = "Anthropic"

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        default_model: Optional[str] = None,
        timeout: float = 300,
    ):
        self.default_model = (
            default_model
            or os.getenv("ANTHROPIC_DEFAULT_MODEL")
            or DEFAULT_MODEL
        )

        env_key = os.getenv("ANTHROPIC_API_KEY")
        if env_key:
            env_key = env_key.strip()
        key = api_key or env_key or self._load_key_file()
        if not key:
            raise LLMAuthenticationError(
                "No Anthropic API key. Set ANTHROPIC_API_KEY, pass api_key, or create ~/.anthropic"
            )

        try:
            import anthropic  # type: ignore[import-not-found]
        except ImportError as e:
            raise LLMError(
                'Anthropic SDK not installed. Run: pip install "sw4rm-sdk[anthropic]"'
            ) from e

        super().__init__(anthropic, key, timeout)
        # No timeout here: ProviderClient has the only one. If both ended at the same
        # moment, the SDK could take our cancellation for its own timeout and retry.
        self._client = anthropic.AsyncAnthropic(
            api_key=key, timeout=None, http_client=http_client(anthropic)
        )

    @staticmethod
    def _load_key_file() -> Optional[str]:
        """Load API key from ~/.anthropic file."""
        try:
            path = Path.home() / ".anthropic"
            if path.exists():
                return path.read_text().strip()
        except Exception:
            pass
        return None

    def _request(
        self,
        prompt: str,
        system_prompt: Optional[str],
        max_tokens: int,
        temperature: Optional[float],
        model: Optional[str],
    ) -> dict[str, Any]:
        name = model or self.default_model
        request: dict[str, Any] = {
            "model": _MODEL_ALIASES.get(name, name),
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
        }
        if system_prompt:
            request["system"] = system_prompt
        if temperature is not None:
            # New SDK versions have no such parameter, and new models refuse it.
            request["extra_body"] = {"temperature": temperature}
        return request

    async def query(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        max_tokens: int = _DEFAULT_MAX_TOKENS,
        temperature: Optional[float] = None,
        model: Optional[str] = None,
    ) -> LLMResponse:
        """Send a query to Anthropic and get a complete response."""
        request = self._request(prompt, system_prompt, max_tokens, temperature, model)
        response = await self._complete(
            prompt, system_prompt, self._client.messages.create(**request)
        )
        await self._rate_limiter.record_success()

        # Other blocks, such as thinking, can come before the text.
        content = "".join(
            block.text
            for block in getattr(response, "content", None) or []
            if getattr(block, "type", None) == "text"
        ).strip()
        stopped = getattr(response, "stop_reason", None)
        self._check_answer(stopped, bool(content))

        usage_data = getattr(response, "usage", None)
        return LLMResponse(
            content=content,
            model=getattr(response, "model", request["model"]),
            usage={
                "input_tokens": int(getattr(usage_data, "input_tokens", 0) or 0),
                "output_tokens": int(getattr(usage_data, "output_tokens", 0) or 0),
            },
        )

    async def stream_query(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        max_tokens: int = _DEFAULT_MAX_TOKENS,
        temperature: Optional[float] = None,
        model: Optional[str] = None,
    ) -> AsyncIterator[str]:
        """Stream a query response chunk by chunk.

        Raises LLMError if the stream ends before the answer is complete.
        """
        request = self._request(prompt, system_prompt, max_tokens, temperature, model)
        has_text = finished = False
        stopped = None
        async for event in self._events(
            prompt, system_prompt, self._client.messages.create(**request, stream=True)
        ):
            kind = getattr(event, "type", None)
            if kind == "content_block_delta" and event.delta.type == "text_delta":
                has_text = has_text or bool(event.delta.text.strip())
                yield event.delta.text
            elif kind == "message_delta":
                stopped = event.delta.stop_reason or stopped
            elif kind == "message_stop":
                finished = True
        if not finished:
            raise LLMError("Anthropic stream ended before the answer was complete")
        await self._rate_limiter.record_success()
        self._check_answer(stopped, has_text)
