"""Groq LLM client for SW4RM agents.

Thin wrapper around the Groq SDK. No tool-calling or diagnostic mode —
just prompt in, text out, with rate limiting.

Credentials (in order):
    1. api_key constructor parameter
    2. GROQ_API_KEY environment variable
    3. ~/.groq file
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

# Groq names this as the replacement for llama-3.3-70b-versatile, which it
# shut down on 2026-08-16: https://console.groq.com/docs/deprecations
DEFAULT_MODEL = "openai/gpt-oss-120b"


class GroqClient(ProviderClient):
    """LLM client for Groq API.

    Credentials resolved from (in order):
        1. ``api_key`` constructor parameter
        2. ``GROQ_API_KEY`` environment variable
        3. ``~/.groq`` file (plain text, one line)

    Environment variables:
        GROQ_API_KEY: API key override
        GROQ_DEFAULT_MODEL: Default model override
        GROQ_BASE_URL: Another address for the API, such as a test server

    ``timeout`` is in seconds. It limits a whole ``query()``, retries included,
    and in ``stream_query()`` each wait for the next event. Redirects are refused.
    """

    provider = "Groq"

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        default_model: Optional[str] = None,
        timeout: float = 120,
    ):
        self.default_model = (
            default_model
            or os.getenv("GROQ_DEFAULT_MODEL")
            or DEFAULT_MODEL
        )

        env_key = os.getenv("GROQ_API_KEY")
        if env_key:
            env_key = env_key.strip()
        key = api_key or env_key or self._load_key_file()
        if not key:
            raise LLMAuthenticationError(
                "No Groq API key. Set GROQ_API_KEY, pass api_key, or create ~/.groq"
            )

        try:
            import groq
        except ImportError as e:
            raise LLMError(
                'Groq SDK not installed. Run: pip install "sw4rm-sdk[groq]"'
            ) from e

        super().__init__(groq, key, timeout)
        # No timeout here: ProviderClient has the only one. If both ended at the same
        # moment, the SDK could take our cancellation for its own timeout and retry.
        self._client = groq.AsyncGroq(
            api_key=key, timeout=None, http_client=http_client(groq)
        )

    @staticmethod
    def _load_key_file() -> Optional[str]:
        """Load API key from ~/.groq file."""
        try:
            path = Path.home() / ".groq"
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
        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        request: dict[str, Any] = {
            "model": model or self.default_model,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if temperature is not None:
            request["temperature"] = temperature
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
        """Send a query to Groq and get a complete response."""
        request = self._request(prompt, system_prompt, max_tokens, temperature, model)
        response = await self._complete(
            prompt, system_prompt, self._client.chat.completions.create(**request)
        )
        await self._rate_limiter.record_success()

        if not response.choices:
            raise LLMError("Groq answered without a choice")
        choice = response.choices[0]
        content = choice.message.content or ""
        stopped = getattr(choice, "finish_reason", None)
        self._check_answer(stopped, bool(content.strip()))
        usage = None
        if response.usage:
            usage = {
                "input_tokens": response.usage.prompt_tokens,
                "output_tokens": response.usage.completion_tokens,
            }
        return LLMResponse(
            content=content,
            model=response.model,
            usage=usage,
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
        has_text = False
        stopped = None
        async for chunk in self._events(
            prompt, system_prompt, self._client.chat.completions.create(**request, stream=True)
        ):
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if choice.delta.content:
                has_text = has_text or bool(choice.delta.content.strip())
                yield choice.delta.content
            stopped = choice.finish_reason or stopped
        if stopped is None:
            raise LLMError("Groq stream ended before the answer was complete")
        await self._rate_limiter.record_success()
        self._check_answer(stopped, has_text)
