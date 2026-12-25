import type { EventEmitter } from 'node:events';
import type { RouterClient, StreamItem } from '../clients/router.js';
import { readAck } from '../internal/readAck.js';
import type { EnvelopeBuilt } from '../internal/envelope.js';
import { ErrorCode, TimeoutError, type Sw4rmError } from '../internal/errorMapping.js';
import { ACKLifecycleManager, AckStage, type AckState } from '../internal/runtime/ackLifecycle.js';

export interface SendWithAckOptions {
  /** How long to wait for the first ACK. Default 10000, per spec. */
  receivedTimeoutMs?: number;
  correlationIdHeader?: string; // default 'x-correlation-id'
}

export type AckExtractor = (env: { msg: EnvelopeBuilt }) => { ackFor?: string; stage?: AckStage } | undefined;

const fromPayload = ({ msg }: Pick<StreamItem, 'msg'>) => {
  const ack = msg && readAck(msg);
  return ack && {
    ackFor: ack.ack_for_message_id, stage: ack.ack_stage, note: ack.note, errorCode: ack.error_code,
  };
};

/**
 * Send a message and wait for the receiving agent's first ACK on
 * `inboundStream`, the sender's own stream of incoming messages.
 *
 * Returns the state reached. It can be REJECTED or FAILED, so check its `stage`,
 * `note` and `errorCode`; RECEIVED does not mean that the work is done. Later
 * ACKs are recorded only if something else passes them on. The stage is REJECTED
 * at once if the router accepted the message for nobody. Throws a TimeoutError if no ACK came
 * in time, and the call's error if sending failed. After an error the message
 * may still have arrived.
 *
 * `ackExtractor` is needed only for ACKs in a format of your own.
 */
export async function sendMessageWithAck(
  router: RouterClient,
  inboundStream: Pick<EventEmitter, 'on' | 'removeListener'>,
  envelope: EnvelopeBuilt,
  ackLifecycle: ACKLifecycleManager,
  ackExtractor?: AckExtractor,
  opts?: SendWithAckOptions,
): Promise<AckState> {
  const id = envelope.message_id;
  const receivedTimeoutMs = opts?.receivedTimeoutMs ?? 10000;

  const onData = (item: { msg: any }) => {
    const info: ReturnType<typeof fromPayload> | ReturnType<AckExtractor> =
      ackExtractor ? ackExtractor(item) : fromPayload(item);
    if (info?.ackFor !== id) return;
    const { note, errorCode } = { note: undefined, errorCode: undefined, ...info };
    ackLifecycle.mark(id, info.stage ?? AckStage.RECEIVED, note, errorCode);
  };

  let resolve!: (state: AckState) => void;
  let reject!: (error: unknown) => void;
  const outcome = new Promise<AckState>((onResolve, onReject) => {
    resolve = onResolve;
    reject = onReject;
  });
  // The stream can fail while the message is still being sent.
  outcome.catch(() => undefined);

  let timer: NodeJS.Timeout | undefined;
  const checkStage = () => {
    const state = ackLifecycle.get(id);
    if (state && state.stage !== AckStage.ACK_STAGE_UNSPECIFIED) resolve(state);
  };

  // Listen before sending: the ACK can arrive before the router's own reply.
  const unsubscribe = ackLifecycle.onUpdate(id, checkStage);
  inboundStream.on('data', onData);
  inboundStream.on('error', reject);
  try {
    const sending = router.sendMessage(envelope);
    sending.catch((error: Error) => {
      ackLifecycle.mark(id, AckStage.FAILED, error?.message, (error as Partial<Sw4rmError>)?.code);
    });
    // A stream failure ends the wait even if the send is still pending.
    const result = await Promise.race([sending, outcome.then(() => sending)]);
    if (result?.accepted === false) {
      ackLifecycle.mark(id, AckStage.REJECTED, result.reason, ErrorCode.NO_ROUTE);
    }
    checkStage();
    timer = setTimeout(() => {
      const note = `the router accepted the message, but no ACK arrived within ${receivedTimeoutMs} ms`;
      reject(new TimeoutError(`message ${id}: ${note}`));
      ackLifecycle.mark(id, AckStage.TIMED_OUT, note, ErrorCode.ACK_TIMEOUT);
    }, receivedTimeoutMs);
    return await outcome;
  } finally {
    clearTimeout(timer);
    unsubscribe();
    inboundStream.removeListener('data', onData);
    inboundStream.removeListener('error', reject);
  }
}
