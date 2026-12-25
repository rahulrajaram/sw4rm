import type { AckPayload } from './ack.js';
import { MessageType } from './envelope.js';
import { ErrorCode } from './errorMapping.js';
import { AckStage } from './runtime/ackLifecycle.js';

/** A stage or error code given by number or name; 0 if it is unknown. */
function enumNumber(names: object, value: unknown): number {
  const number = typeof value === 'string' ? (names as Record<string, unknown>)[value] : value;
  return typeof number === 'number' ? number : 0;
}

/** The fields of a protobuf `sw4rm.common.Ack`. Throws if the bytes are not one. */
function decodeAck(bytes: Uint8Array): Record<number, unknown> {
  const fields: Record<number, unknown> = {};
  let at = 0;
  const varint = (): number => {
    let value = 0;
    for (let shift = 0; shift < 35; shift += 7) {
      const byte = bytes[at++];
      if (byte === undefined) break;
      value += (byte & 0x7f) * 2 ** shift;
      if (byte < 0x80) return value;
    }
    throw new Error('not an Ack');
  };
  while (at < bytes.length) {
    const key = varint();
    const wireType = key & 7;
    if (wireType !== 0 && wireType !== 2) throw new Error('not an Ack');
    const value = varint();
    if (wireType === 2) {
      if (at + value > bytes.length) throw new Error('not an Ack');
      fields[key >>> 3] = new TextDecoder('utf-8', { fatal: true }).decode(bytes.subarray(at, at + value));
      at += value;
    } else {
      fields[key >>> 3] = value;
    }
  }
  return fields;
}

/**
 * The ACK inside a received envelope, or undefined if it holds none.
 *
 * The payload is JSON if the content type says so or if it starts with a brace,
 * which no protobuf `sw4rm.common.Ack` does. The other routers tell them apart
 * like this too. An unknown stage or error code becomes 0.
 */
export function readAck(
  envelope: { message_type: MessageType | string; content_type?: string; payload?: Uint8Array },
): Required<AckPayload> | undefined {
  const type = envelope.message_type;
  if (type !== MessageType.ACKNOWLEDGEMENT && type !== 'ACKNOWLEDGEMENT') return undefined;
  const bytes = envelope.payload ?? new Uint8Array(0);
  let id: unknown, stage: unknown, code: unknown, note: unknown;
  try {
    if (envelope.content_type?.toLowerCase().includes('json') || bytes[0] === 0x7b) { // {
      const ack = JSON.parse(Buffer.from(bytes).toString('utf8'));
      // Protobuf's own JSON encoders write lowerCamelCase names.
      id = ack.ack_for_message_id ?? ack.ackForMessageId;
      stage = ack.ack_stage ?? ack.ackStage;
      code = ack.error_code ?? ack.errorCode;
      note = ack.note;
    } else {
      ({ 1: id, 2: stage, 3: code, 4: note } = decodeAck(bytes));
    }
  } catch {
    return undefined;
  }
  if (typeof id !== 'string' || id === '') return undefined;
  return {
    ack_for_message_id: id,
    ack_stage: enumNumber(AckStage, stage),
    error_code: enumNumber(ErrorCode, code),
    note: typeof note === 'string' ? note : '',
  };
}
