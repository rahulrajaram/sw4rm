import { expect, it } from 'vitest';
import { ACKLifecycleManager, AckStage } from '../src/internal/runtime/ackLifecycle.js';
import { MessageProcessor, MessageType } from '../src/internal/runtime/messageProcessor.js';

// Received envelopes carry the enum name; built ones carry its number.
it.each(['DATA', MessageType.DATA])('finds the handler for message type %j', async (message_type) => {
  const ack = new ACKLifecycleManager();
  const processor = new MessageProcessor(ack);
  const handled: string[] = [];
  processor.registerHandler(MessageType.DATA, () => { handled.push('data'); });
  processor.setDefaultHandler(() => { handled.push('default'); });
  await processor.process({ message_id: 'm1', correlation_id: 'c', message_type });
  await processor.process({ message_id: 'm2', correlation_id: 'c', message_type: 'SOMETHING_NEW' });
  expect(handled).toEqual(['data', 'default']);
  expect(ack.get('m1')?.stage).toBe(AckStage.FULFILLED);
});
