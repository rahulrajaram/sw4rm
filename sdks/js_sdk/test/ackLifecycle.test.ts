import { describe, it, expect } from 'vitest';
import { ACKLifecycleManager, AckStage } from '../src/internal/runtime/ackLifecycle.js';

describe('ACK lifecycle', () => {
  it('tracks and reconciles', () => {
    const m = new ACKLifecycleManager();
    m.mark('mid', AckStage.RECEIVED);
    expect(m.get('mid')?.stage).toBe(AckStage.RECEIVED);
    m.reconcileLateAck('mid', AckStage.FULFILLED);
    expect(m.get('mid')?.stage).toBe(AckStage.FULFILLED);
  });

  const ids = (m: ACKLifecycleManager) => m.toJSON().map((a) => a.messageId).sort();

  it('stays within its limit, dropping finished entries before unfinished ones', () => {
    const m = new ACKLifecycleManager({ maxEntries: 3 });
    m.mark('open-1', AckStage.RECEIVED);
    m.mark('done', AckStage.FULFILLED);
    m.mark('open-2', AckStage.READ);
    m.mark('new-1', AckStage.RECEIVED);
    expect(ids(m)).toEqual(['new-1', 'open-1', 'open-2']);

    m.mark('open-1', AckStage.READ); // now the most recently updated
    m.mark('new-2', AckStage.RECEIVED);
    expect(ids(m)).toEqual(['new-1', 'new-2', 'open-1']);
  });

  it('is bounded by default and when restoring saved entries', () => {
    const m = new ACKLifecycleManager();
    for (let i = 0; i < 10_050; i++) m.mark(`m${i}`, AckStage.FULFILLED);
    expect(m.toJSON()).toHaveLength(10_000);
    expect(m.get('m0')).toBeUndefined();

    const small = new ACKLifecycleManager({ maxEntries: 2 });
    small.fromJSON(m.toJSON());
    expect(ids(small)).toEqual(['m10048', 'm10049']);
  });

  it('rejects a limit that could not hold an entry', () => {
    expect(() => new ACKLifecycleManager({ maxEntries: 0 })).toThrow(RangeError);
  });
});
