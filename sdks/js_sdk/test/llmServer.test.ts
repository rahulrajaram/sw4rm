import http from 'node:http';
import { once } from 'node:events';
import type { AddressInfo } from 'node:net';
import os from 'node:os';
import { inspect } from 'node:util';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AnthropicClient } from '../src/llm/anthropic.js';
import { createLlmClient } from '../src/llm/factory.js';
import { GroqClient } from '../src/llm/groq.js';
import { LlmContextLengthError, LlmError, LlmTimeoutError } from '../src/llm/client.js';
import { TokenBucket, buildRateLimiterConfig, resetGlobalRateLimiter } from '../src/llm/rateLimiter.js';

const KEY = 'test-key-0123456789';
type Handler = (request: http.IncomingMessage, response: http.ServerResponse, body: string) => void;

const servers: http.Server[] = [];

async function serve(handler: Handler): Promise<string> {
  const server = http.createServer(async (request, response) => {
    let body = '';
    for await (const part of request) body += part;
    handler(request, response, body);
  });
  servers.push(server);
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  return `http://127.0.0.1:${(server.address() as AddressInfo).port}/`;
}

/** Create a client whose provider answers at `url`. */
function pointedAt<T>(url: string, client: T): T {
  // Only the first request of a call goes to the provider's own address.
  vi.stubGlobal('fetch', (_provider: string, init: RequestInit) => realFetch(url, init));
  return client;
}

const realFetch = globalThis.fetch;
beforeEach(() => resetGlobalRateLimiter());
afterEach(() => {
  vi.unstubAllGlobals();
  for (const server of servers.splice(0)) {
    server.closeAllConnections();
    server.close();
  }
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

const providers = [
  {
    name: 'Anthropic',
    create: (url: string, timeoutMs = 5000) => pointedAt(url, new AnthropicClient({ apiKey: KEY, timeoutMs })),
    chunk: { type: 'content_block_delta', delta: { type: 'text_delta', text: 'part' } },
    tooLong: { error: { type: 'invalid_request_error', message: 'prompt is too long: 9 > 8' } },
    cut: (text: string) => ({ content: [{ type: 'text', text }], stop_reason: 'max_tokens' }),
    cutEvents: (text: string) => [
      { type: 'content_block_delta', delta: { type: 'text_delta', text } },
      { type: 'message_delta', delta: { stop_reason: 'max_tokens' } },
      { type: 'message_stop' },
    ],
  },
  {
    name: 'Groq',
    create: (url: string, timeoutMs = 5000) => pointedAt(url, new GroqClient({ apiKey: KEY, timeoutMs })),
    chunk: { choices: [{ delta: { content: 'part' } }] },
    tooLong: { error: { message: 'Please reduce the length: context length exceeded' } },
    cut: (text: string) => ({ choices: [{ message: { content: text }, finish_reason: 'length' }] }),
    cutEvents: (text: string) => [
      { choices: [{ delta: { content: text } }] },
      { choices: [{ delta: {}, finish_reason: 'length' }] },
      '[DONE]',
    ],
  },
];

describe.each(providers)('$name against a local server', ({ create, chunk, tooLong, cut, cutEvents }) => {
  const read = async (client: AnthropicClient | GroqClient, stream: boolean) => {
    if (!stream) return [(await client.query('the prompt')).content];
    const parts: string[] = [];
    for await (const part of client.streamQuery('the prompt')) parts.push(part);
    return parts;
  };

  it.each([301, 302, 303, 307, 308])('refuses a %i redirect to another server', async (status) => {
    let contacted = 0;
    const other = await serve((_request, response) => { contacted += 1; response.end('{}'); });
    const url = await serve((_request, response) => response.writeHead(status, { location: other }).end());
    for (const stream of [false, true]) {
      const error = await read(create(url), stream).catch((e: unknown) => e);
      expect(error).toBeInstanceOf(LlmError);
      expect(String(error)).toContain('redirect');
    }
    expect(contacted).toBe(0);
  });

  it('reports an answer that reached the token limit before any text', async () => {
    let text = '';
    const url = await serve((_request, response, body) => {
      const events = cutEvents(text).map((event) => (typeof event === 'string' ? event : JSON.stringify(event)));
      response.end(JSON.parse(body).stream
        ? events.map((event) => `data: ${event}\n\n`).join('') : JSON.stringify(cut(text)));
    });
    for (const stream of [false, true]) {
      for (text of ['', ' \n']) await expect(read(create(url), stream)).rejects.toThrow('max_tokens');
      text = 'cut'; // Text that was cut is still text.
      await expect(read(create(url), stream)).resolves.toEqual(['cut']);
    }
  });

  it('times out when the reply stalls after it started', async () => {
    const url = await serve((_request, response) => {
      response.writeHead(200);
      response.write(`data: ${JSON.stringify(chunk)}\n\n`);
    });
    await expect(read(create(url, 200), false)).rejects.toBeInstanceOf(LlmTimeoutError);
    await expect(read(create(url, 200), true)).rejects.toBeInstanceOf(LlmTimeoutError);
  });

  it.each(['closed', 'reset', 'error event'])('reports a stream that was cut short: %s', async (how) => {
    const url = await serve((_request, response) => {
      response.write(`data: ${JSON.stringify(chunk)}\n\n`, () => {
        if (how === 'reset') setTimeout(() => response.destroy(), 20);
        else if (how === 'closed') response.end();
        else response.end('data: {"type":"error","error":{"message":"Overloaded"}}\n\n');
      });
    });
    const error = await read(create(url), true).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(LlmError);
    if (how === 'error event') expect(String(error)).toContain('Overloaded');
  });

  it('gives typed errors for bad JSON and a long prompt', async () => {
    const replies: [number, string][] = [[200, '<html>'], [400, JSON.stringify(tooLong)]];
    const url = await serve((_request, response) => {
      const [status, text] = replies.shift()!;
      response.writeHead(status).end(text);
    });
    await expect(read(create(url), false)).rejects.toThrow(/not a JSON object/);
    await expect(read(create(url), false)).rejects.toBeInstanceOf(LlmContextLengthError);
  });

  it('sends a temperature only when the caller sets one', async () => {
    const bodies: Record<string, unknown>[] = [];
    const url = await serve((_request, response, body) => {
      bodies.push(JSON.parse(body));
      response.end('{}');
    });
    await create(url).query('hello');
    await create(url).query('hello', { temperature: 0 });
    expect('temperature' in bodies[0]).toBe(false);
    expect(bodies[1].temperature).toBe(0);
  });

  it('never prints the key', () => {
    const client = create('http://127.0.0.1:1/');
    expect(client.apiKey).toBe(KEY);
    expect(inspect(client, { depth: 9, showHidden: true })).not.toContain(KEY);
    expect(JSON.stringify(client)).not.toContain(KEY);
  });
});

it('asks Anthropic for its current model with room for thinking', async () => {
  let sent: Record<string, unknown> = {};
  const url = await serve((_request, response, body) => {
    sent = JSON.parse(body);
    response.end('{"content":[{"type":"thinking","thinking":"x"},{"type":"text","text":"hi"}]}');
  });
  expect((await pointedAt(url, new AnthropicClient({ apiKey: KEY })).query('q')).content).toBe('hi');
  expect(sent).toMatchObject({ model: 'claude-sonnet-5-6', max_tokens: 16000 });
});

it('treats an empty key variable as missing', () => {
  vi.stubEnv('GROQ_API_KEY', ' ');
  vi.spyOn(os, 'homedir').mockReturnValue('/nonexistent');
  expect(() => new GroqClient()).toThrow(/No Groq API key/);
});

it('warns once that the default client is a mock', () => {
  vi.stubEnv('LLM_CLIENT_TYPE', '');
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
  createLlmClient();
  createLlmClient();
  createLlmClient({ clientType: 'mock' });
  expect(warn).toHaveBeenCalledOnce();
  warn.mockRestore();
});

it('refuses a request that never fits the budget, and a limit that is no number', async () => {
  await expect(new TokenBucket({ tokensPerMinute: 1000 }).acquire(5000)).rejects.toBeInstanceOf(LlmError);
  vi.stubEnv('LLM_RATE_LIMIT_TOKENS_PER_MIN', 'abc');
  expect(() => buildRateLimiterConfig()).toThrow(/LLM_RATE_LIMIT_TOKENS_PER_MIN/);
  expect(buildRateLimiterConfig({ tokensPerMinute: 5000 }).tokensPerMinute).toBe(5000);
});
