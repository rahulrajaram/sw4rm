import { describe, it, expect } from 'vitest';
import os from 'node:os';
import { ProtocolClient } from '../src/clients/protocol.js';
import { buildEnvelope, MessageType } from '../src/internal/envelope.js';
import { ValidationError } from '../src/internal/errorMapping.js';

describe('envelope builder', () => {
  it('sets default content_type to application/json when no payload', () => {
    const env = buildEnvelope({ producer_id: 'first', message_type: MessageType.DATA });
    expect(env.content_type).toBe('application/json');
    expect(env.sequence_number).toBe(1); // Aligned with Python/Rust
    expect(env.hlc_timestamp).toBeTruthy(); // Always set
  });
  
  it('names this machine in the default HLC timestamp', () => {
    const env = buildEnvelope({ producer_id: 'a', message_type: MessageType.DATA, timestamp: new Date(5) });
    expect(env.hlc_timestamp).toBe(`HLC:5000:0:${os.hostname()}`);
  });

  it('sets content_type to application/octet-stream for payload without explicit content_type', () => {
    const env = buildEnvelope({ producer_id: 'a', message_type: MessageType.DATA, payload: new Uint8Array([1,2,3]) });
    expect(env.content_type).toBe('application/octet-stream');
    expect(env.content_length).toBe(3);
  });
  
  it('respects explicit content_type when provided', () => {
    const env = buildEnvelope({ producer_id: 'a', message_type: MessageType.DATA, payload: new Uint8Array([1,2,3]), content_type: 'application/custom' });
    expect(env.content_type).toBe('application/custom');
    expect(env.content_length).toBe(3);
  });
  
  it('computes content_length and sets all required defaults', () => {
    const env = buildEnvelope({ producer_id: 'a', message_type: MessageType.DATA, payload: new Uint8Array([1,2,3]), content_type: 'application/octet-stream' });
    expect(env.content_length).toBe(3);
    expect(env.message_id).toBeTruthy();
    expect(env.correlation_id).toBeTruthy();
    expect(env.content_type).toBe('application/octet-stream');
    expect(env.hlc_timestamp).toBeTruthy(); // Always present
  });

  const input = { producer_id: 'p', message_type: MessageType.DATA };

  it('numbers the envelopes of each producer', () => {
    const [first, , last] = ['numbered', 'another', 'numbered'].map((producer_id) =>
      buildEnvelope({ producer_id, message_type: MessageType.DATA }));
    expect([first.sequence_number, last.sequence_number]).toEqual([1, 2]);
  });

  it('refuses unknown types and an empty producer ID', () => {
    expect(buildEnvelope({ ...input, message_type: 'DATA' as never }).message_type).toBe('DATA');
    for (const message_type of ['DATTA', 'toString', '2', 99]) {
      expect(() => buildEnvelope({ ...input, message_type } as never)).toThrow(ValidationError);
    }
    expect(() => buildEnvelope({ ...input, producer_id: '' })).toThrow(/producer_id/);
  });

  it('builds an envelope that ProtocolClient accepts', async () => {
    const client = new ProtocolClient({ address: '127.0.0.1:1' });
    // Past the checks of the message, the call fails with a gRPC status.
    await expect(client.call('/sw4rm.router.RouterService/SendMessage', { msg: buildEnvelope(input) }))
      .rejects.toMatchObject({ code: expect.any(Number) });
    client.close();
  });
});

