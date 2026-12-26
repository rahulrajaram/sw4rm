// Copyright 2025 Rahul Rajaram
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

/** HTTP plumbing shared by the LLM provider clients. */

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import { LlmAuthenticationError, LlmError, LlmTimeoutError } from './client.js';

export type JsonObject = Record<string, unknown>;

export interface LlmHttpRequest {
  /** Provider name used in error messages. */
  provider: string;
  url: string;
  headers: Record<string, string>;
  body: JsonObject;
  /** How long to wait for the whole reply or, when streaming, for each part. */
  timeoutMs: number;
  /** Turn an HTTP error status into the provider's error type. */
  mapError: (status: number, body: JsonObject | null, message: string) => LlmError;
}

/** The first line of `file` in the home directory, or null if it has none. */
export function readKeyFile(file: string): string | null {
  try {
    const text = fs.readFileSync(path.join(os.homedir(), file), 'utf-8');
    return text.split(/\r?\n/)[0].trim() || null;
  } catch {
    return null; // no readable key file
  }
}

/** The first usable key: the option, then the variable, then the file. */
export function resolveApiKey(
  provider: string,
  option: string | undefined,
  variable: string,
  file: string,
): string {
  const key = option?.trim() || process.env[variable]?.trim() || readKeyFile(file);
  if (!key) {
    throw new LlmAuthenticationError(
      `No ${provider} API key. Set ${variable}, pass apiKey, or create ~/${file}`,
    );
  }
  return key;
}

/** Limits every wait of one request, and turns failures into LlmErrors. */
class Exchange {
  private readonly controller = new AbortController();
  private timer: NodeJS.Timeout | undefined;

  constructor(private readonly provider: string, private readonly timeoutMs: number) {
    this.restart();
  }

  get signal(): AbortSignal {
    return this.controller.signal;
  }

  /** Allow another full timeout from now. */
  restart(): void {
    this.stop();
    this.timer = setTimeout(() => this.controller.abort(), this.timeoutMs);
  }

  /** A pending timer would keep the process alive. */
  stop(): void {
    clearTimeout(this.timer);
  }

  async run<T>(step: () => Promise<T>): Promise<T> {
    try {
      return await step();
    } catch (error) {
      if (error instanceof LlmError) throw error;
      if (this.controller.signal.aborted) {
        throw new LlmTimeoutError(`${this.provider} request timed out after ${this.timeoutMs}ms`);
      }
      throw new LlmError(`${this.provider} network error: ${String(error)}`);
    }
  }
}

async function open(request: LlmHttpRequest, exchange: Exchange): Promise<Response> {
  const { provider } = request;
  const response = await fetch(request.url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...request.headers },
    body: JSON.stringify(request.body),
    signal: exchange.signal,
    // Following a redirect would hand the key and the prompt to another server.
    redirect: 'manual',
  });
  if (response.type === 'opaqueredirect' || (response.status >= 300 && response.status < 400)) {
    await response.body?.cancel();
    throw new LlmError(
      `${provider} answered with a redirect (${response.status}), which this client does not follow`,
    );
  }
  if (!response.ok) {
    // The status counts, even if the rest of the answer is lost.
    const text = await response.text().catch(() => '');
    const { body, message } = parseError(text, response.statusText);
    throw request.mapError(response.status, body, message);
  }
  return response;
}

/** POST a JSON body and return the JSON reply, or throw an LlmError. */
export async function postJson(request: LlmHttpRequest): Promise<JsonObject> {
  const exchange = new Exchange(request.provider, request.timeoutMs);
  try {
    const text = await exchange.run(async () => (await open(request, exchange)).text());
    const reply = parseObject(text);
    if (reply === null) throw new LlmError(`${request.provider} sent a reply that is not a JSON object`);
    return reply;
  } finally {
    exchange.stop();
  }
}

function parseError(text: string, fallback: string): { body: JsonObject | null; message: string } {
  const body = parseObject(text);
  const message = (body?.['error'] as JsonObject | undefined)?.['message'];
  return { body, message: typeof message === 'string' ? message : fallback };
}

/**
 * POST a JSON body and yield the payload of each `data:` line of the
 * Server-Sent Events reply.
 *
 * Throws if the reply ends before the caller has seen its end marker and
 * stopped reading. Stopping closes the connection.
 */
export async function* postForSse(request: LlmHttpRequest): AsyncGenerator<string> {
  const { provider, timeoutMs } = request;
  const exchange = new Exchange(provider, timeoutMs);
  let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
  let exhausted = false;
  try {
    const response = await exchange.run(() => open(request, exchange));
    if (!response.body) throw new LlmError(`${provider} streaming response has no body`);
    reader = response.body.getReader();
    const source = reader;
    const decoder = new TextDecoder();
    let buffer = '';
    while (!exhausted) {
      exchange.restart();
      const { done, value } = await exchange.run(() => source.read());
      // The time that the caller spends on a chunk does not count.
      exchange.stop();
      exhausted = done;
      buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      // The last line is incomplete until the stream ends.
      buffer = done ? '' : lines.pop() ?? '';
      for (const line of lines) {
        const trimmed = line.trim();
        if (trimmed.startsWith('data:')) yield trimmed.slice(5).trim();
      }
    }
    throw new LlmError(`${provider} stream ended before the answer was complete`);
  } finally {
    exchange.stop();
    // Without this, an abandoned stream keeps its connection open.
    if (!exhausted) await reader?.cancel().catch(() => undefined);
    reader?.releaseLock();
  }
}

/** Parse JSON text, or return null when it is not a JSON object. */
export function parseObject(text: string): JsonObject | null {
  try {
    const value: unknown = JSON.parse(text);
    return value !== null && typeof value === 'object' && !Array.isArray(value)
      ? (value as JsonObject)
      : null;
  } catch {
    return null;
  }
}

/** Throw if the model reached the token limit before it wrote any text. */
export function requireText(provider: string, stopReason: unknown, hasText: boolean): void {
  if (hasText || (stopReason !== 'max_tokens' && stopReason !== 'length')) return;
  throw new LlmError(`${provider} used all of max_tokens before it wrote any text; raise maxTokens`);
}
