import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AnthropicClient } from '../src/llm/anthropic.js';
import { GroqClient } from '../src/llm/groq.js';
import { LlmError, LlmRateLimitError, LlmTimeoutError } from '../src/llm/client.js';
import { getGlobalRateLimiter, resetGlobalRateLimiter } from '../src/llm/rateLimiter.js';

const providers = [
  {
    name: 'Anthropic',
    create: () => new AnthropicClient({ apiKey: 'key', timeoutMs: 1000 }),
    chunk: (text: string) => ({ type: 'content_block_delta', delta: { type: 'text_delta', text } }),
    end: '{"type":"message_stop"}',
    reply: { content: [{ type: 'text', text: 'hi' }], usage: { input_tokens: 2, output_tokens: 3 } },
  },
  {
    name: 'Groq',
    create: () => new GroqClient({ apiKey: 'key', timeoutMs: 1000 }),
    chunk: (text: string) => ({ choices: [{ delta: { content: text } }] }),
    end: '[DONE]',
    reply: {
      choices: [{ message: { content: 'hi' } }],
      usage: { prompt_tokens: 2, completion_tokens: 3 },
    },
  },
];

describe.each(providers)('$name HTTP behaviour', ({ create, chunk, end, reply }) => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    resetGlobalRateLimiter();
    vi.useFakeTimers();
    vi.stubGlobal('fetch', fetchMock);
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    fetchMock.mockReset();
  });

  /** A streaming response that stays open, and a spy on its cancellation. */
  function openStream(...lines: string[]) {
    const cancel = vi.fn();
    const bytes = new TextEncoder().encode(lines.map((line) => `data: ${line}\n\n`).join(''));
    const body = new ReadableStream({ start: (c) => c.enqueue(bytes), cancel });
    fetchMock.mockResolvedValue(new Response(body));
    return cancel;
  }

  async function collect(limit = Infinity): Promise<string[]> {
    const texts: string[] = [];
    for await (const text of create().streamQuery('hello')) {
      texts.push(text);
      if (texts.length >= limit) break;
    }
    return texts;
  }

  it('returns the reply and its usage', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify(reply)));
    const response = await create().query('hello', { model: 'm', systemPrompt: 'be brief' });
    expect(response).toEqual({
      content: 'hi',
      model: 'm',
      usage: { input_tokens: 2, output_tokens: 3 },
    });
    expect(fetchMock.mock.calls[0][1].body).toContain('be brief');
  });

  it('streams text, skips malformed chunks and stops at the end marker', async () => {
    openStream(JSON.stringify(chunk('a')), '{broken', 'null', JSON.stringify(chunk('b')), end,
      JSON.stringify(chunk('late')));
    expect(await collect()).toEqual(['a', 'b']);
  });

  it('reads characters split across parts, and an end marker without a newline', async () => {
    const text = `data: ${JSON.stringify(chunk('a'))}\n\ndata: ${JSON.stringify(chunk('\u00e9'))}\n\ndata: ${end}`;
    const bytes = new TextEncoder().encode(text);
    const body = new ReadableStream({
      start(controller) {
        for (const byte of bytes) controller.enqueue(Uint8Array.of(byte));
        controller.close();
      },
    });
    fetchMock.mockResolvedValue(new Response(body));
    expect(await collect()).toEqual(['a', '\u00e9']);
  });

  it('closes the response when the caller stops early', async () => {
    const cancel = openStream(JSON.stringify(chunk('a')), JSON.stringify(chunk('b')));
    expect(await collect(1)).toEqual(['a']);
    expect(cancel).toHaveBeenCalledOnce();
  });

  it('leaves no timer behind when the request fails', async () => {
    fetchMock.mockRejectedValue(new TypeError('connection refused'));
    await expect(create().query('hello')).rejects.toThrow(/network error.*connection refused/);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('times out when no response arrives', async () => {
    fetchMock.mockImplementation((_url, { signal }) => new Promise((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason));
    }));
    const failure = expect(create().query('hello')).rejects.toBeInstanceOf(LlmTimeoutError);
    await vi.advanceTimersByTimeAsync(1000);
    await failure;
  });

  it('maps error statuses, with or without a JSON body', async () => {
    fetchMock.mockResolvedValueOnce(new Response('{"error":{"message":"slow down"}}', { status: 429 }));
    await expect(create().query('hello')).rejects.toBeInstanceOf(LlmRateLimitError);
    fetchMock.mockResolvedValueOnce(new Response('oops', { status: 500, statusText: 'Broken' }));
    const error = await create().query('hello').catch((e: unknown) => e);
    expect(error).toBeInstanceOf(LlmError);
    expect((error as Error).message).toMatch(/500.*Broken/);
    fetchMock.mockResolvedValueOnce(new Response('{"error":{"message":123}}', { status: 500, statusText: 'Broken' }));
    await expect(create().query('hello')).rejects.toThrow(/500.*Broken/);
    const cut = new ReadableStream({ start: (controller) => controller.error(new Error('reset')) });
    fetchMock.mockResolvedValueOnce(new Response(cut, { status: 429 }));
    await expect(create().query('hello')).rejects.toBeInstanceOf(LlmRateLimitError);
  });
});

it('lowers the budget when Anthropic reports a rate limit inside a stream', async () => {
  resetGlobalRateLimiter();
  vi.stubGlobal('fetch', async () => new Response(
    'data: {"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}\n\n'));
  const before = getGlobalRateLimiter().currentTokensPerMinute;
  await expect(new AnthropicClient({ apiKey: 'key' }).streamQuery('hello').next())
    .rejects.toBeInstanceOf(LlmRateLimitError);
  expect(getGlobalRateLimiter().currentTokensPerMinute).toBeLessThan(before);
  vi.unstubAllGlobals();
});
