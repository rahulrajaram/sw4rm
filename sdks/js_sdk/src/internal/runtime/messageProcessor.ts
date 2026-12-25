// MessageProcessor with handler registry and basic error handling

import { ErrorCode, Sw4rmError } from '../errorMapping.js';
import { AckStage, ACKLifecycleManager, isFinished } from './ackLifecycle.js';

export enum MessageType {
  MESSAGE_TYPE_UNSPECIFIED = 0,
  CONTROL = 1,
  DATA = 2,
  HEARTBEAT = 3,
  NOTIFICATION = 4,
  ACKNOWLEDGEMENT = 5,
  HITL_INVOCATION = 6,
  WORKTREE_CONTROL = 7,
  NEGOTIATION = 8,
  TOOL_CALL = 9,
  TOOL_RESULT = 10,
  TOOL_ERROR = 11,
}

export interface EnvelopeLike {
  message_id: string;
  /** The number, or the name that a received envelope carries, e.g. 'DATA'. */
  message_type: MessageType | string;
  correlation_id: string;
  payload?: Uint8Array;
  idempotency_token?: string;
}

type Handler = (env: EnvelopeLike) => Promise<void> | void;

export class MessageProcessor {
  private handlers = new Map<MessageType, Handler>();
  private defaultHandler?: Handler;
  private ack: ACKLifecycleManager;
  // Message IDs and idempotency tokens whose handler is running.
  private readonly running = new Set<string>();

  constructor(ack: ACKLifecycleManager) {
    this.ack = ack;
  }

  registerHandler(type: MessageType, handler: Handler) {
    this.handlers.set(type, handler);
  }

  setDefaultHandler(handler: Handler) {
    this.defaultHandler = handler;
  }

  /**
   * Run the handler for a message. The outcome is in the ACK lifecycle manager.
   *
   * A message that is finished is not handled again. While a handler runs, the
   * same message or another one with the same idempotency token does not start
   * a second one: the first is ignored, the other is rejected. To recognize
   * work that was finished earlier, look its token up in a
   * `PersistentActivityBuffer` first.
   */
  async process(env: EnvelopeLike): Promise<void> {
    const id = `id:${env.message_id}`;
    const token = env.idempotency_token ? `token:${env.idempotency_token}` : id;
    const before = this.ack.get(env.message_id);
    if (this.running.has(id) || (before && isFinished(before))) return;
    if (this.running.has(token)) {
      this.reject(env, 'another attempt with this idempotency token is in progress', ErrorCode.ALREADY_IN_PROGRESS);
      return;
    }
    this.running.add(id).add(token);
    try {
      this.ack.mark(env.message_id, AckStage.RECEIVED);
      const type = typeof env.message_type === 'string'
        ? MessageType[env.message_type as keyof typeof MessageType]
        : env.message_type;
      const handler = this.handlers.get(type) ?? this.defaultHandler;
      if (!handler) {
        this.reject(env, `no handler for message type ${env.message_type}`, ErrorCode.UNSUPPORTED_MESSAGE_TYPE);
        return;
      }
      await handler(env);
      this.ack.mark(env.message_id, AckStage.FULFILLED);
    } catch (err: any) {
      const code = err instanceof Sw4rmError ? err.code : ErrorCode.INTERNAL_ERROR;
      this.ack.mark(env.message_id, AckStage.FAILED, err?.message ?? String(err), code);
    } finally {
      this.running.delete(id);
      this.running.delete(token);
    }
  }

  private reject(env: EnvelopeLike, note: string, code: ErrorCode): void {
    this.ack.mark(env.message_id, AckStage.REJECTED, note, code);
  }
}
