import { EventEmitter } from 'node:events';
import type * as grpc from '@grpc/grpc-js';
import { RouterClient } from '../clients/router.js';

export interface ResilientOptions {
  initialBackoffMs?: number;
  maxBackoffMs?: number;
  multiplier?: number;
}

/** Stop reconnecting and close the current stream. */
export type ResilientStream = EventEmitter & { stop(): void };

/**
 * Receive an agent's messages, opening a new stream whenever one fails or ends.
 *
 * Emits `data` for each message, and `reconnecting` just before each new
 * attempt with the next delay and the error, if any, that ended the last one.
 * Delays grow up to `maxBackoffMs` and start again from `initialBackoffMs` once
 * a stream has worked.
 */
export function createResilientIncomingStream(
  router: RouterClient,
  agentId: string,
  opts?: ResilientOptions,
): ResilientStream {
  const initialBackoff = opts?.initialBackoffMs ?? 500;
  const maxBackoff = opts?.maxBackoffMs ?? 8000;
  const mult = opts?.multiplier ?? 2;
  let backoff = initialBackoff;
  let stopped = false;
  let current: grpc.ClientReadableStream<any> | undefined;
  let timer: NodeJS.Timeout | undefined;

  const start = () => {
    const stream = router.streamIncoming(agentId);
    const startedAt = Date.now();
    current = stream;
    let finished = false;
    const worked = () => { backoff = initialBackoff; };
    // A failed gRPC stream can emit both `error` and `end`.
    const finish = (error?: Error) => {
      if (stopped || finished) return;
      finished = true;
      // A quiet stream proves itself only by staying open.
      if (Date.now() - startedAt > maxBackoff) worked();
      const delay = backoff;
      backoff = Math.min(maxBackoff, backoff * mult);
      timer = setTimeout(() => {
        emitter.emit('reconnecting', backoff, error);
        if (!stopped) start();
      }, delay);
    };
    stream.on('metadata', worked);
    stream.on('data', (msg) => {
      worked();
      if (!stopped) emitter.emit('data', msg);
    });
    stream.on('error', finish);
    stream.on('end', () => finish());
  };

  const emitter: ResilientStream = Object.assign(new EventEmitter(), {
    stop: () => {
      stopped = true;
      clearTimeout(timer);
      current?.cancel?.();
      current = undefined;
    },
  });

  start();
  return emitter;
}
