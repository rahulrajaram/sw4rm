import { ErrorCode, ValidationError } from './errorMapping.js';
import { AckStage } from './runtime/ackLifecycle.js';
import { EnvelopeBuilt, MessageType, buildEnvelope } from './envelope.js';

export interface AckPayload {
  ack_for_message_id: string;
  ack_stage: number; // AckStage enum numeric value
  error_code?: number; // default for a failure: INTERNAL_ERROR, or ACK_TIMEOUT for TIMED_OUT
  note?: string;
}

const DEFAULT_ERROR: Readonly<Record<number, ErrorCode>> = {
  [AckStage.RECEIVED]: ErrorCode.ERROR_CODE_UNSPECIFIED,
  [AckStage.READ]: ErrorCode.ERROR_CODE_UNSPECIFIED,
  [AckStage.FULFILLED]: ErrorCode.ERROR_CODE_UNSPECIFIED,
  [AckStage.REJECTED]: ErrorCode.INTERNAL_ERROR,
  [AckStage.FAILED]: ErrorCode.INTERNAL_ERROR,
  [AckStage.TIMED_OUT]: ErrorCode.ACK_TIMEOUT,
};

export function buildAckEnvelope(params: {
  producer_id: string;
  correlation_id?: string;
  ack: AckPayload;
  content_type?: 'application/json';
}): EnvelopeBuilt {
  const { ack_for_message_id, ack_stage } = params.ack;
  if (!ack_for_message_id || !(ack_stage in DEFAULT_ERROR)) {
    throw new ValidationError('an ACK needs an ack_for_message_id and an ack_stage from 1 to 6');
  }
  const ack = { ...params.ack, error_code: params.ack.error_code || DEFAULT_ERROR[ack_stage] };
  const payloadBytes = new TextEncoder().encode(JSON.stringify(ack));
  return buildEnvelope({
    producer_id: params.producer_id,
    correlation_id: params.correlation_id,
    message_type: MessageType.ACKNOWLEDGEMENT,
    content_type: params.content_type ?? 'application/json',
    payload: payloadBytes,
  });
}

