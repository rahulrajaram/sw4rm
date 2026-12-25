/**
 * Anthropic LLM client for SW4RM agents.
 *
 * Thin wrapper around the Anthropic Messages REST API using native `fetch()`.
 * Handles system-message normalization (Anthropic uses a top-level `system`
 * param, not an in-band system message).
 *
 * Credentials (in order):
 *   1. `apiKey` constructor parameter
 *   2. `ANTHROPIC_API_KEY` environment variable
 *   3. `~/.anthropic` file (plain text, one line)
 *
 * @module llm/anthropic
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

const DEFAULT_MODEL = 'claude-sonnet-4-20250514';
const BASE_URL = 'https://api.anthropic.com/v1/messages';
const ANTHROPIC_VERSION = '2023-06-01';

/** Options for constructing an AnthropicClient. */
export interface AnthropicClientOptions {
  /** API key override (takes precedence over env / dotfile). */
  apiKey?: string;
  /** Default model to use for queries. */
  defaultModel?: string;
  /** Request timeout in milliseconds. */
  timeoutMs?: number;
}

/**
 * LLM client for the Anthropic Messages API.
 *
 * Credentials are resolved from (in order):
 *   1. `apiKey` constructor option
 *   2. `ANTHROPIC_API_KEY` environment variable
 *   3. `~/.anthropic` file (plain text, one line)
 *
 * Environment variables:
 *   - `ANTHROPIC_API_KEY`: API key override
 *   - `ANTHROPIC_DEFAULT_MODEL`: Default model override
 */
export class AnthropicClient implements LlmClient {
  /** The resolved API key. */
  readonly apiKey: string;
  /** The default model used when none is specified per-call. */
  readonly defaultModel: string;

  private readonly timeoutMs: number;
  private readonly rateLimiter: TokenBucket;

  constructor(opts?: AnthropicClientOptions) {
    this.defaultModel =
      opts?.defaultModel ??
      process.env['ANTHROPIC_DEFAULT_MODEL'] ??
      DEFAULT_MODEL;

    const envKey = process.env['ANTHROPIC_API_KEY']?.trim();
    const resolved = opts?.apiKey ?? envKey ?? AnthropicClient.loadKeyFile();

    if (!resolved) {
      throw new LlmAuthenticationError(
        'No Anthropic API key. Set ANTHROPIC_API_KEY, pass apiKey, or create ~/.anthropic',
      );
    }
    this.apiKey = resolved;
    this.timeoutMs = opts?.timeoutMs ?? 300_000;
    this.rateLimiter = getGlobalRateLimiter();
  }

  /**
   * Load API key from ~/.anthropic file.
   *
   * @returns The key string, or null if the file does not exist.
   */
  static loadKeyFile(): string | null {
    try {
      const keyPath = path.join(os.homedir(), '.anthropic');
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
      return new LlmAuthenticationError(
        `Anthropic auth failed (${status}): ${message}`,
      );
    }
    if (status === 429) {
      this.rateLimiter.recordRateLimit();
      return new LlmRateLimitError(
        `Anthropic rate limit exceeded: ${message}`,
      );
    }
    if (status === 408 || status === 504) {
      return new LlmTimeoutError(
        `Anthropic request timed out (${status}): ${message}`,
      );
    }
    // Anthropic error type for context length
    const errorType = body?.['error'] as Record<string, unknown> | undefined;
    const errType = errorType?.['type'] as string | undefined;
    if (errType === 'invalid_request_error') {
      const msg = message.toLowerCase();
      if (msg.includes('context') || msg.includes('token')) {
        return new LlmContextLengthError(
          `Anthropic context length exceeded: ${message}`,
        );
      }
    }
    // Billing / credit errors
    const lowerMsg = message.toLowerCase();
    if (lowerMsg.includes('credit balance') || lowerMsg.includes('billing')) {
      return new LlmAuthenticationError(
        `Anthropic billing error: ${message}`,
      );
    }
    return new LlmError(`Anthropic API error (${status}): ${message}`);
  }

  // -- Public API ----------------------------------------------------------

  /**
   * Send a query to Anthropic and get a complete response.
   *
   * System prompts are sent via the top-level `system` parameter rather
   * than as a system message in the messages array, per the Anthropic API
   * specification.
   *
   * @param prompt - The user prompt/query.
   * @param opts   - Optional query configuration.
   * @returns LlmResponse with generated content and metadata.
   */
  async query(prompt: string, opts?: QueryOptions): Promise<LlmResponse> {
    const response = await this.send(prompt, opts);
    const data = (await response.json()) as JsonObject;
    this.rateLimiter.recordSuccess();

    const usage = data['usage'] as JsonObject | undefined;
    return {
      content: textFromBlocks(data['content'] as JsonObject[] | undefined),
      model: (data['model'] as string) ?? opts?.model ?? this.defaultModel,
      usage: {
        input_tokens: (usage?.['input_tokens'] as number) ?? 0,
        output_tokens: (usage?.['output_tokens'] as number) ?? 0,
      },
    };
  }

  /**
   * Stream a query response chunk by chunk.
   *
   * Uses Server-Sent Events (SSE) streaming from the Anthropic API.
   * System prompts are sent via the top-level `system` parameter.
   *
   * @param prompt - The user prompt/query.
   * @param opts   - Optional query configuration.
   * @yields Text chunks as they arrive from the API.
   */
  async *streamQuery(
    prompt: string,
    opts?: QueryOptions,
  ): AsyncGenerator<string> {
    const response = await this.send(prompt, opts, { stream: true });
    for await (const payload of readSseData(response, 'Anthropic')) {
      const event = parseSseObject(payload);
      if (event?.['type'] === 'message_stop') break;
      const text = event && textFromDelta(event);
      if (text) yield text;
    }
    this.rateLimiter.recordSuccess();
  }

  /** Wait for rate-limit budget, then send one Messages API request. */
  private async send(
    prompt: string,
    opts?: QueryOptions,
    extra: JsonObject = {},
  ): Promise<Response> {
    const systemPrompt = opts?.systemPrompt;
    await this.rateLimiter.acquire(this.estimateTokens(prompt, systemPrompt));
    return postJson({
      provider: 'Anthropic',
      url: BASE_URL,
      headers: {
        'x-api-key': this.apiKey,
        'anthropic-version': ANTHROPIC_VERSION,
      },
      body: {
        model: opts?.model ?? this.defaultModel,
        messages: [{ role: 'user', content: prompt }],
        max_tokens: opts?.maxTokens ?? 4096,
        temperature: opts?.temperature ?? 1.0,
        ...extra,
        ...(systemPrompt ? { system: systemPrompt } : {}),
      },
      timeoutMs: this.timeoutMs,
      mapError: (status, body, message) => this.mapError(status, body, message),
    });
  }
}

/** Join the text blocks of a complete response. */
function textFromBlocks(blocks: JsonObject[] | undefined): string {
  return (blocks ?? [])
    .filter((block) => block['type'] === 'text' && typeof block['text'] === 'string')
    .map((block) => block['text'] as string)
    .join('')
    .trim();
}

/** The text added by one streaming event, if any. */
function textFromDelta(event: JsonObject): string | undefined {
  if (event['type'] !== 'content_block_delta') return undefined;
  const delta = event['delta'] as JsonObject | undefined;
  return delta?.['type'] === 'text_delta' ? (delta['text'] as string | undefined) : undefined;
}
