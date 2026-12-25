import { expect, it } from 'vitest';
import { ErrorCode } from '../src/internal/errorMapping.js';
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

const setUp = () => {
  const ack = new ACKLifecycleManager();
  return { ack, processor: new MessageProcessor(ack) };
};
const message = (message_id: string, idempotency_token?: string) => (
  { message_id, correlation_id: 'c', message_type: 'DATA', idempotency_token });

it('rejects a type without a handler', async () => {
  const { ack, processor } = setUp();
  await processor.process(message('m1'));
  expect(ack.get('m1')).toMatchObject({
    stage: AckStage.REJECTED, errorCode: ErrorCode.UNSUPPORTED_MESSAGE_TYPE,
  });
});

it('runs work once while it is in progress, and not again when it is finished', async () => {
  const { ack, processor } = setUp();
  let runs = 0;
  let finish = () => {};
  processor.setDefaultHandler(() => { runs += 1; return new Promise<void>((resolve) => { finish = resolve; }); });
  const first = processor.process(message('m1', 't'));
  await processor.process(message('m1', 't'));
  await processor.process(message('m2', 't'));
  expect(ack.get('m2')).toMatchObject({ stage: AckStage.REJECTED, errorCode: ErrorCode.ALREADY_IN_PROGRESS });
  finish();
  await first;
  await processor.process(message('m1'));
  expect(ack.get('m1')?.stage).toBe(AckStage.FULFILLED);
  expect(runs).toBe(1);
});
