"""What the clients of paid HTTP providers share: limits, deadlines and errors."""

from __future__ import annotations

import asyncio
import traceback
from typing import Any, AsyncIterator, Awaitable, Optional, TypeVar

from sw4rm.llm.client import (
    LLMAuthenticationError,
    LLMClient,
    LLMContextLengthError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from sw4rm.llm.rate_limiter import get_global_rate_limiter

T = TypeVar("T")

_CONTEXT_HINTS = ("context length", "context_length", "context window", "prompt is too long")
_BILLING_HINTS = ("credit balance", "billing")


def http_client(sdk: Any) -> Any:
    """Return the provider SDK's HTTP client, set to refuse redirects.

    The SDKs follow redirects by default. That would hand the prompt, and with
    some of them the API key, to whatever host the answer names.
    """
    factory = getattr(sdk, "DefaultAsyncHttpxClient", None)
    if factory is None:
        name = getattr(sdk, "__name__", "provider")
        raise LLMError(f"The installed {name} package is too old. Run: pip install -U {name}")
    return factory(follow_redirects=False)


class ProviderClient(LLMClient):
    """Base of the clients that call a provider with an API key."""

    provider: str

    def __init__(self, sdk: Any, api_key: str, timeout: float) -> None:
        self._sdk = sdk
        self.api_key = api_key
        self.timeout = timeout
        self._rate_limiter = get_global_rate_limiter()

    async def _reserve(self, prompt: str, system_prompt: Optional[str]) -> None:
        """Wait for the shared budget. About four characters make a token."""
        tokens = max((len(prompt) + len(system_prompt or "")) // 4, 100)
        config = self._rate_limiter.config
        budget = config.tokens_per_minute * config.burst_allowance
        if config.enabled and tokens > budget:
            raise LLMRateLimitError(
                f"The prompt needs about {tokens} tokens, more than the whole budget of "
                f"{budget:.0f}. Raise LLM_RATE_LIMIT_TOKENS_PER_MIN or shorten it."
            )
        await self._rate_limiter.acquire(tokens)

    async def _complete(
        self, prompt: str, system_prompt: Optional[str], request: Awaitable[T]
    ) -> T:
        """Send ``request`` within one deadline that covers waiting and retries."""

        async def send() -> T:
            await self._reserve(prompt, system_prompt)
            return await request

        try:
            response = await asyncio.wait_for(send(), self.timeout)
        except Exception as e:
            raise await self._translate(e) from self._cause(e)
        finally:
            close = getattr(request, "close", None)
            if close is not None:
                close()  # Does nothing to a request that was sent.
        return response

    async def _events(
        self, prompt: str, system_prompt: Optional[str], request: Awaitable[Any]
    ) -> AsyncIterator[Any]:
        """Yield the events of a stream. The deadline applies to each wait for one."""
        stream = await self._complete(prompt, system_prompt, request)
        try:
            events = stream.__aiter__()
            while True:
                try:
                    event = await asyncio.wait_for(events.__anext__(), self.timeout)
                except StopAsyncIteration:
                    return
                except Exception as e:
                    raise await self._translate(e) from self._cause(e)
                yield event
        finally:
            await stream.close()

    def _cause(self, error: Exception) -> Optional[Exception]:
        """Return ``error``, or None if a traceback that shows it would show the key."""
        shown = traceback.format_exception(type(error), error, error.__traceback__)
        return None if self.api_key in "".join(shown) else error

    async def _translate(self, error: Exception) -> LLMError:
        """Turn a provider or network error into the documented type."""
        if isinstance(error, LLMError):
            return error
        text = str(error).replace(self.api_key, "[redacted]")
        status = getattr(error, "status_code", None)
        timeout_type = getattr(self._sdk, "APITimeoutError", None)
        if isinstance(error, asyncio.TimeoutError) or status == 408 or (
            isinstance(timeout_type, type) and isinstance(error, timeout_type)
        ):
            return LLMTimeoutError(
                f"{self.provider} request timed out after {self.timeout} s. {text}".rstrip()
            )
        if status == 429:
            await self._rate_limiter.record_rate_limit()
            return LLMRateLimitError(f"{self.provider} rate limit exceeded: {text}")
        lowered = text.lower()
        if status in (401, 402, 403) or any(hint in lowered for hint in _BILLING_HINTS):
            return LLMAuthenticationError(f"{self.provider} auth or billing failed: {text}")
        if status == 413 or any(hint in lowered for hint in _CONTEXT_HINTS):
            return LLMContextLengthError(f"{self.provider} prompt is too long: {text}")
        if isinstance(status, int) and 300 <= status < 400:
            return LLMError(
                f"{self.provider} answered with a redirect (HTTP {status}), which is refused "
                "because it could send the prompt and key to another host. Check the base URL."
            )
        return LLMError(f"{self.provider} API error: {text}")

    def _check_answer(self, stopped: Optional[str], has_text: bool) -> None:
        """Raise if the answer is no answer. ``stopped`` is the provider's reason."""
        if stopped == "refusal":
            raise LLMError(f"{self.provider} model refused the request (stop reason: refusal)")
        if stopped in ("max_tokens", "length") and not has_text:
            raise LLMError(
                f"{self.provider} model used all max_tokens before it wrote any text "
                f"(stop reason: {stopped}). Raise max_tokens."
            )


__all__ = ["ProviderClient", "http_client"]
