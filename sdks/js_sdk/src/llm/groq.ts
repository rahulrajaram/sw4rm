/**
 * Groq LLM client for SW4RM agents.
 *
 * Thin wrapper around the Groq REST API using native `fetch()`.
 * No tool-calling or diagnostic mode -- just prompt in, text out,
 * with rate limiting.
 *
 * Credentials (in order):
 *   1. `apiKey` constructor parameter
 *   2. `GROQ_API_KEY` environment variable
 *   3. `~/.groq` file (plain text, one line)
 *
 * @module llm/groq
 */

import type { LlmClient, LlmResponse, QueryOptions } from './client.js';
import {
  LlmAuthenticationError,
  LlmContextLengthError,
  LlmError,
  LlmRateLimitError,
  LlmTimeoutError,
} from './client.js';
import { parseObject, postForSse, postJson, readKeyFile, requireText, resolveApiKey, type JsonObject, type LlmHttpRequest } from './http.js';
import { getGlobalRateLimiter } from './rateLimiter.js';
import type { TokenBucket } from './rateLimiter.js';

const DEFAULT_MODEL = 'openai/gpt-oss-120b';
const BASE_URL = 'https://api.groq.com/openai/v1/chat/completions';

/** Options for constructing a GroqClient. */
export interface GroqClientOptions {
  /** API key override (takes precedence over env / dotfile). */
  apiKey?: string;
  /** Default model to use for queries. */
  defaultModel?: string;
  /**
   * How long to wait for a complete answer or, when streaming, for each part
   * of it, in milliseconds.
   */
  timeoutMs?: number;
}

/**
 * LLM client for the Groq API (OpenAI-compatible chat completions).
 *
 * Credentials are resolved from (in order):
 *   1. `apiKey` constructor option
 *   2. `GROQ_API_KEY` environment variable
 *   3. `~/.groq` file (plain text, one line)
 *
 * Environment variables:
 *   - `GROQ_API_KEY`: API key override
 *   - `GROQ_DEFAULT_MODEL`: Default model override
 */
export class GroqClient implements LlmClient {
  // Private, so that printing or serializing a client never shows the key.
  readonly #apiKey: string;
  /** The default model used when none is specified per-call. */
  readonly defaultModel: string;

  private readonly timeoutMs: number;
  private readonly rateLimiter: TokenBucket;

  constructor(opts?: GroqClientOptions) {
    this.defaultModel =
      opts?.defaultModel || process.env['GROQ_DEFAULT_MODEL'] || DEFAULT_MODEL;
    this.#apiKey = resolveApiKey('Groq', opts?.apiKey, 'GROQ_API_KEY', '.groq');
    this.timeoutMs = opts?.timeoutMs ?? 120_000;
    this.rateLimiter = getGlobalRateLimiter();
  }

  /** The resolved API key. */
  get apiKey(): string {
    return this.#apiKey;
  }

  /** The key in `~/.groq`, or null if there is none. */
  static loadKeyFile(): string | null {
    return readKeyFile('.groq');
  }

  // -- Helpers -------------------------------------------------------------

  private estimateTokens(
    prompt: string,
    systemPrompt?: string,
  ): number {
    let total = prompt.length;
    if (systemPrompt) total += systemPrompt.length;
    return Math.max(Math.floor(total / 4), 100);
  }

  private buildMessages(
    prompt: string,
    systemPrompt?: string,
  ): Array<{ role: string; content: string }> {
    const messages: Array<{ role: string; content: string }> = [];
    if (systemPrompt) {
      messages.push({ role: 'system', content: systemPrompt });
    }
    messages.push({ role: 'user', content: prompt });
    return messages;
  }

  /**
   * Map an HTTP error response to the appropriate LlmError subclass.
   *
   * @param status  - HTTP status code.
   * @param body    - Parsed response body (if available).
   * @param message - Raw error message.
   */
  private mapError(
    status: number,
    body: Record<string, unknown> | null,
    message: string,
  ): LlmError {
    if (status === 401 || status === 402 || status === 403) {
      return new LlmAuthenticationError(`Groq auth failed (${status}): ${message}`);
    }
    if (status === 429) {
      this.rateLimiter.recordRateLimit();
      return new LlmRateLimitError(`Groq rate limit exceeded: ${message}`);
    }
    if (status === 408 || status === 504) {
      return new LlmTimeoutError(`Groq request timed out (${status}): ${message}`);
    }
    // Groq uses OpenAI error codes -- check for context_length_exceeded
    const errorObj = body?.['error'] as Record<string, unknown> | undefined;
    const code = errorObj?.['code'];
    if (code === 'context_length_exceeded' || message.toLowerCase().includes('context length')) {
      return new LlmContextLengthError(`Groq context length exceeded: ${message}`);
    }
    return new LlmError(`Groq API error (${status}): ${message}`);
  }

  // -- Public API ----------------------------------------------------------

  /**
   * Send a query to Groq and get a complete response.
   *
   * @param prompt - The user prompt/query.
   * @param opts   - Optional query configuration.
   * @returns LlmResponse with generated content and metadata.
   */
  async query(prompt: string, opts?: QueryOptions): Promise<LlmResponse> {
    const data = await postJson(await this.request(prompt, opts));
    this.rateLimiter.recordSuccess();

    // Parse OpenAI-compatible response
    const choice = firstChoice(data);
    const message = choice?.['message'] as JsonObject | undefined;
    const content = (message?.['content'] as string) ?? '';
    requireText('Groq', choice?.['finish_reason'], content.trim() !== '');
    const usage = data['usage'] as JsonObject | undefined;
    return {
      content,
      model: (data['model'] as string) ?? opts?.model ?? this.defaultModel,
      usage: usage
        ? {
            input_tokens: (usage['prompt_tokens'] as number) ?? 0,
            output_tokens: (usage['completion_tokens'] as number) ?? 0,
          }
        : undefined,
    };
  }

  /**
   * Stream a query response chunk by chunk.
   *
   * Uses Server-Sent Events (SSE) streaming from the Groq API.
   *
   * @param prompt - The user prompt/query.
   * @param opts   - Optional query configuration.
   * @yields Text chunks as they arrive from the API.
   */
  async *streamQuery(prompt: string, opts?: QueryOptions): AsyncGenerator<string> {
    const request = await this.request(prompt, opts, { stream: true });
    let stopReason: unknown;
    let hasText = false;
    for await (const payload of postForSse(request)) {
      if (payload === '[DONE]') {
        this.rateLimiter.recordSuccess();
        requireText('Groq', stopReason, hasText);
        return;
      }
      const chunk = parseObject(payload);
      const error = chunk?.['error'] as JsonObject | undefined;
      if (error) {
        throw this.mapError(200, chunk, String(error['message'] ?? 'the stream reported an error'));
      }
      const choice = chunk ? firstChoice(chunk) : undefined;
      stopReason = choice?.['finish_reason'] ?? stopReason;
      const delta = choice?.['delta'] as JsonObject | undefined;
      const content = delta?.['content'] as string | undefined;
      if (content) {
        hasText ||= content.trim() !== '';
        yield content;
      }
    }
  }

  /** Wait for rate-limit budget, then describe one chat completion request. */
  private async request(
    prompt: string,
    opts?: QueryOptions,
    extra: JsonObject = {},
  ): Promise<LlmHttpRequest> {
    const systemPrompt = opts?.systemPrompt;
    await this.rateLimiter.acquire(this.estimateTokens(prompt, systemPrompt));
    return {
      provider: 'Groq',
      url: BASE_URL,
      headers: { Authorization: `Bearer ${this.#apiKey}` },
      body: {
        model: opts?.model ?? this.defaultModel,
        messages: this.buildMessages(prompt, systemPrompt),
        max_tokens: opts?.maxTokens ?? 4096,
        ...(opts?.temperature === undefined ? {} : { temperature: opts.temperature }),
        ...extra,
      },
      timeoutMs: this.timeoutMs,
      mapError: (status, body, message) => this.mapError(status, body, message),
    };
  }
}

function firstChoice(data: JsonObject): JsonObject | undefined {
  const choices = data['choices'] as JsonObject[] | undefined;
  return choices?.[0];
}
