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

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import type { LlmClient, LlmResponse, QueryOptions } from './client.js';
import {
  LlmAuthenticationError,
  LlmContextLengthError,
  LlmError,
  LlmRateLimitError,
  LlmTimeoutError,
} from './client.js';
import { parseSseObject, postJson, readSseData, type JsonObject } from './http.js';
import { getGlobalRateLimiter } from './rateLimiter.js';
import type { TokenBucket } from './rateLimiter.js';

const DEFAULT_MODEL = 'llama-3.3-70b-versatile';
const BASE_URL = 'https://api.groq.com/openai/v1/chat/completions';

/** Options for constructing a GroqClient. */
export interface GroqClientOptions {
  /** API key override (takes precedence over env / dotfile). */
  apiKey?: string;
  /** Default model to use for queries. */
  defaultModel?: string;
  /** Request timeout in milliseconds. */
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
  /** The resolved API key. */
  readonly apiKey: string;
  /** The default model used when none is specified per-call. */
  readonly defaultModel: string;

  private readonly timeoutMs: number;
  private readonly rateLimiter: TokenBucket;

  constructor(opts?: GroqClientOptions) {
    this.defaultModel =
      opts?.defaultModel ??
      process.env['GROQ_DEFAULT_MODEL'] ??
      DEFAULT_MODEL;

    const envKey = process.env['GROQ_API_KEY']?.trim();
    const resolved = opts?.apiKey ?? envKey ?? GroqClient.loadKeyFile();

    if (!resolved) {
      throw new LlmAuthenticationError(
        'No Groq API key. Set GROQ_API_KEY, pass apiKey, or create ~/.groq',
      );
    }
    this.apiKey = resolved;
    this.timeoutMs = opts?.timeoutMs ?? 120_000;
    this.rateLimiter = getGlobalRateLimiter();
  }

  /**
   * Load API key from ~/.groq file.
   *
   * @returns The key string, or null if the file does not exist.
   */
  static loadKeyFile(): string | null {
    try {
      const keyPath = path.join(os.homedir(), '.groq');
      if (fs.existsSync(keyPath)) {
        return fs.readFileSync(keyPath, 'utf-8').trim();
      }
    } catch {
      // Silently ignore filesystem errors
    }
    return null;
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
    if (status === 401 || status === 403) {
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
    if (code === 'context_length_exceeded') {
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
    const response = await this.send(prompt, opts);
    const data = (await response.json()) as JsonObject;
    this.rateLimiter.recordSuccess();

    // Parse OpenAI-compatible response
    const message = firstChoice(data)?.['message'] as JsonObject | undefined;
    const usage = data['usage'] as JsonObject | undefined;
    return {
      content: (message?.['content'] as string) ?? '',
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
    const response = await this.send(prompt, opts, { stream: true });
    for await (const payload of readSseData(response, 'Groq')) {
      if (payload === '[DONE]') break;
      const chunk = parseSseObject(payload);
      const delta = chunk && (firstChoice(chunk)?.['delta'] as JsonObject | undefined);
      const content = delta?.['content'] as string | undefined;
      if (content) yield content;
    }
    this.rateLimiter.recordSuccess();
  }

  /** Wait for rate-limit budget, then send one chat completion request. */
  private async send(
    prompt: string,
    opts?: QueryOptions,
    extra: JsonObject = {},
  ): Promise<Response> {
    const systemPrompt = opts?.systemPrompt;
    await this.rateLimiter.acquire(this.estimateTokens(prompt, systemPrompt));
    return postJson({
      provider: 'Groq',
      url: BASE_URL,
      headers: { Authorization: `Bearer ${this.apiKey}` },
      body: {
        model: opts?.model ?? this.defaultModel,
        messages: this.buildMessages(prompt, systemPrompt),
        max_tokens: opts?.maxTokens ?? 4096,
        temperature: opts?.temperature ?? 1.0,
        ...extra,
      },
      timeoutMs: this.timeoutMs,
      mapError: (status, body, message) => this.mapError(status, body, message),
    });
  }
}

function firstChoice(data: JsonObject): JsonObject | undefined {
  const choices = data['choices'] as JsonObject[] | undefined;
  return choices?.[0];
}
