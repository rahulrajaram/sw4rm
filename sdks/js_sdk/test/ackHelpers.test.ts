import { describe, it, expect, vi } from 'vitest';
import { EventEmitter } from 'node:events';
import { buildAckEnvelope } from '../src/internal/ack.js';
import { readAck } from '../src/internal/readAck.js';
import { buildEnvelope } from '../src/internal/envelope.js';
import { ErrorCode, TimeoutError } from '../src/internal/errorMapping.js';
import { sendMessageWithAck, type SendWithAckOptions } from '../src/runtime/ackHelpers.js';
import { ACKLifecycleManager, AckStage } from '../src/internal/runtime/ackLifecycle.js';

class StubRouter {
  calls = 0;
  async sendMessage() { this.calls++; }
}

function makeStream() {
  const e = new EventEmitter();
  // @ts-expect-error minimal compliance
  return e;
}

const extractor = (item: any) => ({ ackFor: item.msg?.ack_for_message_id, stage: item.msg?.ack_stage });

describe('sendMessageWithAck', () => {
  it('resolves when RECEIVED arrives', async () => {
    const router = new StubRouter() as any;
    const stream = makeStream();
    const ack = new ACKLifecycleManager();
    const env: any = { message_id: 'mid', correlation_id: 'c' };
    // Emit an ACK shortly after send
    setTimeout(() => {
      // @ts-expect-error EventEmitter
      (stream as any).emit('data', { msg: { ack_for_message_id: 'mid', ack_stage: AckStage.RECEIVED } });
    }, 10);
    await sendMessageWithAck(router, stream as any, env, ack, extractor, { receivedTimeoutMs: 200 });
    expect(ack.get('mid')?.stage).toBe(AckStage.RECEIVED);
  });

  it('does not miss an ACK that arrives before the router replies', async () => {
    const stream = makeStream() as any;
    const router = {
      async sendMessage() {
        stream.emit('data', { msg: { ack_for_message_id: 'mid', ack_stage: AckStage.RECEIVED } });
      },
    } as any;
    const ack = new ACKLifecycleManager();
    const env: any = { message_id: 'mid', correlation_id: 'c' };
    await sendMessageWithAck(router, stream, env, ack, extractor, { receivedTimeoutMs: 30 });
    expect(ack.get('mid')?.stage).toBe(AckStage.RECEIVED);
  });

  it('waits without polling and notices a stage set elsewhere', async () => {
    vi.useFakeTimers();
    try {
      const stream = makeStream() as any;
      const ack = new ACKLifecycleManager();
      const env: any = { message_id: 'mid', correlation_id: 'c' };
      const sent = sendMessageWithAck(new StubRouter() as any, stream, env, ack, extractor);
      await vi.advanceTimersByTimeAsync(1);
      expect(vi.getTimerCount()).toBe(1); // Only the timeout.
      ack.mark('mid', AckStage.FULFILLED);
      await sent;
      expect(vi.getTimerCount()).toBe(0);
      expect(stream.listenerCount('data') + stream.listenerCount('error')).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it('stops listening when the send fails', async () => {
    const stream = makeStream() as any;
    const router = { sendMessage: () => Promise.reject(new Error('refused')) } as any;
    const env: any = { message_id: 'mid', correlation_id: 'c' };
    await expect(
      sendMessageWithAck(router, stream, env, new ACKLifecycleManager(), extractor),
    ).rejects.toThrow('refused');
    expect(stream.listenerCount('data') + stream.listenerCount('error')).toBe(0);
  });

  it('stops at once when the stream fails during a send that never settles', async () => {
    const stream = makeStream() as any;
    const router = { sendMessage: () => new Promise(() => undefined) } as any;
    const env: any = { message_id: 'mid', correlation_id: 'c' };
    const sent = sendMessageWithAck(router, stream, env, new ACKLifecycleManager(), extractor);
    stream.emit('error', new Error('closed'));
    await expect(sent).rejects.toThrow('closed');
    expect(stream.listenerCount('data') + stream.listenerCount('error')).toBe(0);
  });

  it('times out if no ACK arrives', async () => {
    const router = new StubRouter() as any;
    const stream = makeStream();
    const ack = new ACKLifecycleManager();
    const env: any = { message_id: 'mid2', correlation_id: 'c' };
    await expect(sendMessageWithAck(router, stream as any, env, ack, extractor, { receivedTimeoutMs: 30 })).rejects.toBeTruthy();
    expect(ack.get('mid2')?.stage).toBe(AckStage.TIMED_OUT);
  });

  it.each([
    ['timeout', AckStage.TIMED_OUT],
    ['stream error', undefined],
  ])('leaves no timer running after a %s', async (cause, stage) => {
    vi.useFakeTimers();
    try {
      const stream = makeStream() as any;
      const ack = new ACKLifecycleManager();
      const env: any = { message_id: 'mid3', correlation_id: 'c' };
      const sent = sendMessageWithAck(
        new StubRouter() as any, stream, env, ack, extractor, { receivedTimeoutMs: 30 },
      );
      const rejected = expect(sent).rejects.toBeTruthy();
      await vi.advanceTimersByTimeAsync(1);
      expect(vi.getTimerCount()).toBe(1);
      if (cause === 'stream error') stream.emit('error', new Error('closed'));
      else await vi.advanceTimersByTimeAsync(30);
      await rejected;
      // Checked before time moves on: a leaked timer would fire and be gone.
      expect(vi.getTimerCount()).toBe(0);
      expect(ack.get('mid3')?.stage).toBe(stage);
    } finally {
      vi.useRealTimers();
    }
  });

  const setUp = (accepted = true) => {
    const stream = makeStream() as any;
    const envelope = buildEnvelope({ producer_id: 'sender', message_type: 'DATA' });
    const router = { sendMessage: async () => ({ accepted, reason: accepted ? 'queued' : 'NO_ROUTE: nobody' }) } as any;
    const reply = (ack_stage: AckStage, note?: string) => stream.emit('data', {
      msg: buildAckEnvelope({
        producer_id: 'receiver', ack: { ack_for_message_id: envelope.message_id, ack_stage, note },
      }),
    });
    const send = (options?: SendWithAckOptions) =>
      sendMessageWithAck(router, stream, envelope, new ACKLifecycleManager(), undefined, options);
    return { send, reply };
  };

  it('returns the outcome and its reason', async () => {
    const { send, reply } = setUp();
    const sent = send();
    await Promise.resolve();
    reply(AckStage.FAILED, 'disk full');
    expect(await sent).toMatchObject({
      stage: AckStage.FAILED, note: 'disk full', errorCode: ErrorCode.INTERNAL_ERROR,
    });
  });

  it('returns a refusal by the receiver or the router at once', async () => {
    const { send, reply } = setUp();
    const sent = send();
    await Promise.resolve();
    reply(AckStage.REJECTED, 'no');
    expect(await sent).toMatchObject({ stage: AckStage.REJECTED, note: 'no' });
    expect(await setUp(false).send()).toMatchObject({
      stage: AckStage.REJECTED, note: 'NO_ROUTE: nobody', errorCode: ErrorCode.NO_ROUTE,
    });
  });

  it('says that the message was accepted when no ACK arrives', async () => {
    const error = await setUp().send({ receivedTimeoutMs: 20 }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(TimeoutError);
    expect(String(error)).toMatch(/router accepted.*no ACK arrived/);
  });
});

describe('readAck', () => {
  const read = (payload: Uint8Array, message_type: string | number = 'ACKNOWLEDGEMENT', content_type?: string) =>
    readAck({ message_type, content_type, payload });
  const ack = { ack_for_message_id: 'e\u0301 \u{1F600}', ack_stage: 4, error_code: 99, note: 'x\ny' };
  const json = (value: unknown) => new TextEncoder().encode(JSON.stringify(value));

  it('reads JSON with numbers or names, and protobuf', () => {
    expect(read(json(ack), 5)).toEqual(ack);
    expect(read(json({ ...ack, ack_stage: 'REJECTED', error_code: 'INTERNAL_ERROR' }))).toEqual(ack);
    // ack_for_message_id "m1", REJECTED, INTERNAL_ERROR, note "n"
    const encoded = Uint8Array.of(0x0a, 2, 0x6d, 0x31, 0x10, 4, 0x18, 99, 0x22, 1, 0x6e);
    expect(read(encoded)).toEqual({ ack_for_message_id: 'm1', ack_stage: 4, error_code: 99, note: 'n' });
  });

  it('reads JSON after white space and with the names of protobuf encoders', () => {
    expect(read(new TextEncoder().encode(`\n ${JSON.stringify(ack)}`), 5, 'application/json')).toEqual(ack);
    const { ack_for_message_id: ackForMessageId, ack_stage: ackStage, error_code: errorCode, note } = ack;
    expect(read(json({ ackForMessageId, ackStage, errorCode, note }))).toEqual(ack);
  });

  it('does not read a protobuf ACK as JSON because its ID looks like JSON', () => {
    const id = '"ack_for_message_id":"victim"}'.padEnd(123);
    const payload = Uint8Array.of(10, 123, ...new TextEncoder().encode(id)); // In JSON: a line feed and a brace.
    expect(JSON.parse(new TextDecoder().decode(payload))).toEqual({ ack_for_message_id: 'victim' });
    expect(read(payload, 5, 'application/protobuf')?.ack_for_message_id).toBe(id);
    expect(read(payload)?.ack_for_message_id).toBe(id);
  });

  it('ignores other messages and damaged ones', () => {
    expect(read(json(ack), 'DATA')).toBeUndefined();
    for (const bad of [json({}), json(7), new Uint8Array(0), Uint8Array.of(1, 2, 3), Uint8Array.of(10, 200, 1)]) {
      expect(read(bad)).toBeUndefined();
    }
    expect(read(json({ ...ack, ack_stage: 77, error_code: 'toString' }))).toMatchObject({ error_code: 0, ack_stage: 77 });
  });

  it('gives failures an error code', () => {
    const code = (ack_stage: number) =>
      readAck(buildAckEnvelope({ producer_id: 'p', ack: { ack_for_message_id: 'm', ack_stage } }))?.error_code;
    expect([3, 4, 5, 6].map(code)).toEqual([0, 99, 99, 3]);
    expect(() => code(0)).toThrow(/ack_stage/);
  });
});
