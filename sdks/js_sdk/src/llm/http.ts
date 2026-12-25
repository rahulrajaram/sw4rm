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

import { LlmError, LlmTimeoutError } from './client.js';

export type JsonObject = Record<string, unknown>;

export interface LlmHttpRequest {
  /** Provider name used in error messages. */
  provider: string;
  url: string;
  headers: Record<string, string>;
  body: JsonObject;
  /** How long to wait for the response headers. */
  timeoutMs: number;
  /** Turn an HTTP error status into the provider's error type. */
  mapError: (status: number, body: JsonObject | null, message: string) => LlmError;
}

/** POST a JSON body and return the response, or throw an LlmError. */
export async function postJson(request: LlmHttpRequest): Promise<Response> {
  const { provider, timeoutMs } = request;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let response: Response;
  try {
    response = await fetch(request.url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...request.headers },
      body: JSON.stringify(request.body),
      signal: controller.signal,
    });
  } catch (err: unknown) {
    if (err instanceof Error && err.name === 'AbortError') {
      throw new LlmTimeoutError(`${provider} request timed out after ${timeoutMs}ms`);
    }
    throw new LlmError(`${provider} network error: ${String(err)}`);
  } finally {
    // A pending timer would keep the process alive after a failed request.
    clearTimeout(timer);
  }

  if (!response.ok) {
    const { body, message } = await readError(response);
    throw request.mapError(response.status, body, message);
  }
  return response;
}

async function readError(
  response: Response,
): Promise<{ body: JsonObject | null; message: string }> {
  let body: JsonObject | null = null;
  let message = response.statusText;
  try {
    body = (await response.json()) as JsonObject;
    const error = body?.['error'] as JsonObject | undefined;
    message = (error?.['message'] as string) ?? message;
  } catch {
    // Could not parse error body
  }
  return { body, message };
}

/**
 * Yield the payload of each `data:` line in a Server-Sent Events response.
 *
 * Closes the response when the caller stops reading early.
 */
export async function* readSseData(
  response: Response,
  provider: string,
): AsyncGenerator<string> {
  if (!response.body) {
    throw new LlmError(`${provider} streaming response has no body`);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let exhausted = false;
  try {
    while (!exhausted) {
      const { done, value } = await reader.read();
      exhausted = done;
      buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      // The last line is incomplete until the stream ends.
      buffer = done ? '' : lines.pop() ?? '';
      for (const line of lines) {
        const trimmed = line.trim();
        if (trimmed.startsWith('data: ')) yield trimmed.slice(6);
      }
    }
  } finally {
    // Without this, an abandoned stream keeps its connection open.
    if (!exhausted) await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

/** Parse an SSE payload, or return null when it is not a JSON object. */
export function parseSseObject(payload: string): JsonObject | null {
  try {
    const value: unknown = JSON.parse(payload);
    return value !== null && typeof value === 'object' ? (value as JsonObject) : null;
  } catch {
    return null;
  }
}
