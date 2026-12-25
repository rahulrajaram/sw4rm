// ACK lifecycle helper per spec §11

export enum AckStage {
  ACK_STAGE_UNSPECIFIED = 0,
  RECEIVED = 1,
  READ = 2,
  FULFILLED = 3,
  REJECTED = 4,
  FAILED = 5,
  TIMED_OUT = 6,
}

export interface AckState {
  messageId: string;
  stage: AckStage;
  lastUpdateIso: string;
  note?: string;
  errorCode?: number;
}

export interface ACKLifecycleOptions {
  /** Most entries to keep (default 10000). */
  maxEntries?: number;
}

const FINISHED_STAGES: ReadonlySet<AckStage> = new Set([
  AckStage.FULFILLED,
  AckStage.REJECTED,
  AckStage.FAILED,
  AckStage.TIMED_OUT,
]);

/** Whether a message's outcome is known. */
export function isFinished(state: AckState): boolean {
  return FINISHED_STAGES.has(state.stage);
}

/**
 * In-memory ACK history.
 *
 * It keeps at most `maxEntries` messages. A new message in a full history
 * replaces the least recently updated finished entry or, if none is finished,
 * the least recently updated entry. Use `PersistentActivityBuffer` for records
 * that must not be dropped while unfinished.
 */
export class ACKLifecycleManager {
  // Ordered from least to most recently updated.
  private acks = new Map<string, AckState>();
  private readonly maxEntries: number;
  private readonly listeners = new Map<string, Set<() => void>>();

  constructor(opts?: ACKLifecycleOptions) {
    this.maxEntries = opts?.maxEntries ?? 10000;
    if (!Number.isInteger(this.maxEntries) || this.maxEntries < 1) {
      throw new RangeError('maxEntries must be a positive integer');
    }
  }

  private store(state: AckState): void {
    // Re-insert an existing entry so that it becomes the most recent.
    if (!this.acks.delete(state.messageId) && this.acks.size >= this.maxEntries) {
      this.dropOne();
    }
    this.acks.set(state.messageId, state);
    for (const listener of [...(this.listeners.get(state.messageId) ?? [])]) listener();
  }

  /** Call `listener` whenever this message's state is set. Returns an unsubscribe function. */
  onUpdate(messageId: string, listener: () => void): () => void {
    const listeners = this.listeners.get(messageId) ?? new Set();
    // A new function each time, so that unsubscribing twice, or late, cannot
    // remove another subscription.
    const own = () => listener();
    this.listeners.set(messageId, listeners.add(own));
    return () => {
      listeners.delete(own);
      if (listeners.size === 0 && this.listeners.get(messageId) === listeners) {
        this.listeners.delete(messageId);
      }
    };
  }

  private dropOne(): void {
    for (const [messageId, state] of this.acks) {
      if (FINISHED_STAGES.has(state.stage)) {
        this.acks.delete(messageId);
        return;
      }
    }
    const oldest = this.acks.keys().next();
    if (!oldest.done) this.acks.delete(oldest.value);
  }

  /**
   * Set a message's stage. The first final stage stays and a stage never goes
   * back; anything else, or an unknown stage, is logged and ignored.
   */
  mark(messageId: string, stage: AckStage, note?: string, errorCode?: number) {
    const before = this.acks.get(messageId);
    const current = before?.stage;
    const known = AckStage[stage] !== undefined;
    if (!known || (current !== undefined && (FINISHED_STAGES.has(current) || stage < current))) {
      if (stage !== current) {
        console.warn(
          `[ack] ignored stage ${AckStage[stage] ?? String(stage)} for ${JSON.stringify(messageId)}`
          + (before === undefined ? '' : `, which is ${AckStage[before.stage]} since ${before.lastUpdateIso}`)
          + `; received at ${new Date().toISOString()}`,
        );
      }
      return;
    }
    const st: AckState = {
      messageId,
      stage,
      lastUpdateIso: new Date().toISOString(),
      note,
      errorCode,
    };
    this.store(st);
  }

  get(messageId: string): AckState | undefined {
    return this.acks.get(messageId);
  }

  recent(limit = 100): AckState[] {
    const arr = [...this.acks.values()].sort((a, b) => a.lastUpdateIso.localeCompare(b.lastUpdateIso));
    return arr.slice(Math.max(0, arr.length - limit));
  }

  reconcileLateAck(messageId: string, stage: AckStage) {
    const curr = this.acks.get(messageId);
    if (!curr || curr.stage === stage) return;
    this.mark(messageId, stage, 'late_ack_reconciled');
  }

  toJSON(): AckState[] {
    return [...this.acks.values()].sort((a, b) => a.lastUpdateIso.localeCompare(b.lastUpdateIso));
  }

  fromJSON(states: AckState[]) {
    this.acks.clear();
    for (const s of states) this.store(s);
  }
}
