import type * as grpc from '@grpc/grpc-js';
import { RouterClient } from '../clients/router.js';
import { ACKLifecycleManager, AckStage } from '../internal/runtime/ackLifecycle.js';
import { EnvelopeBuilt } from '../internal/envelope.js';

export interface SendWithAckOptions {
  receivedTimeoutMs?: number; // default 10000 per spec
  correlationIdHeader?: string; // default 'x-correlation-id'
}

export type AckExtractor = (env: { msg: EnvelopeBuilt }) => { ackFor?: string; stage?: AckStage } | undefined;

export async function sendMessageWithAck(
  router: RouterClient,
  inboundStream: grpc.ClientReadableStream<{ msg: EnvelopeBuilt }>,
  envelope: EnvelopeBuilt,
  ackLifecycle: ACKLifecycleManager,
  ackExtractor: AckExtractor,
  opts?: SendWithAckOptions,
): Promise<void> {
  const receivedTimeoutMs = opts?.receivedTimeoutMs ?? 10000;

  // Do not prematurely mark RECEIVED; wait for actual ACK or timeout

  const onData = (item: { msg: EnvelopeBuilt }) => {
    const info = ackExtractor(item);
    if (!info) return;
    if (info.ackFor === envelope.message_id) {
      if (info.stage !== undefined) {
        ackLifecycle.mark(envelope.message_id, info.stage);
      } else {
        ackLifecycle.mark(envelope.message_id, AckStage.RECEIVED);
      }
    }
  };

  let resolve!: () => void;
  let reject!: (error: unknown) => void;
  const received = new Promise<void>((onResolve, onReject) => {
    resolve = onResolve;
    reject = onReject;
  });
  // The stream can fail while the message is still being sent.
  received.catch(() => undefined);

  // Resolve when stage advances to at least RECEIVED; caller may await further stages separately
  const checkStage = () => {
    const stage = ackLifecycle.get(envelope.message_id)?.stage;
    if (stage === AckStage.RECEIVED || stage === AckStage.READ || stage === AckStage.FULFILLED) {
      resolve();
    }
  };

  // Listen before sending: the ACK can arrive before the router's own reply.
  const unsubscribe = ackLifecycle.onUpdate(envelope.message_id, checkStage);
  inboundStream.on('data', onData);
  inboundStream.on('error', reject);
  let timeout: NodeJS.Timeout | undefined;
  try {
    const sent = router.sendMessage(envelope);
    // A stream failure ends the wait even if the send is still pending.
    await Promise.race([sent, received]);
    await sent;
    checkStage();
    timeout = setTimeout(() => {
      reject(new Error('ACK RECEIVED timeout exceeded'));
      ackLifecycle.mark(envelope.message_id, AckStage.TIMED_OUT, 'received_timeout');
    }, receivedTimeoutMs);
    await received;
  } finally {
    clearTimeout(timeout);
    unsubscribe();
    inboundStream.removeListener('data', onData);
    inboundStream.removeListener('error', reject);
  }
}
