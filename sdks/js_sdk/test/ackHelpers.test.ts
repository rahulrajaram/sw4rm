import { describe, it, expect, vi } from 'vitest';
import { EventEmitter } from 'node:events';
import { sendMessageWithAck } from '../src/runtime/ackHelpers.js';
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
});
