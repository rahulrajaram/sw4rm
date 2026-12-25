#!/usr/bin/env tsx

// Reference router. It gives every message to every agent that has ever opened
// a stream, except its producer. An ACK goes only to the producer of the
// message it is for. Everything is kept in memory.

import * as grpc from '@grpc/grpc-js';
import { randomUUID } from 'node:crypto';
import { buildAckEnvelope } from '../../src/internal/ack.ts';
import { ErrorCode } from '../../src/internal/errorMapping.ts';
import { readAck } from '../../src/internal/readAck.ts';
import { AckStage } from '../../src/internal/runtime/ackLifecycle.ts';
import { addHealthService, isMain, loadService, numberFromEnv, quoted, runService } from './service.ts';

const SERVICE = 'sw4rm.router.RouterService';
const service = loadService('router.proto', SERVICE);

// A gRPC client refuses larger items by default. Its stream then breaks, and
// breaks again on every reconnection, so later messages never arrive.
const MAX_ITEM_BYTES = 4 * 1024 * 1024;
const MAX_SEQ = '9223372036854775807';

/** How many deliveries an agent can leave unacknowledged before it gets no more. */
const MAX_IN_FLIGHT = 1000;

/** How many messages the router remembers the producer of, for their ACKs. */
const MAX_REMEMBERED_PRODUCERS = 100_000;

interface Message {
  envelope: any;
  /** When it is too late to deliver it; Infinity without `ttl_ms`. */
  expiresAt: number;
  /** Copies that wait or are in flight. */
  copies: number;
  /** Whether any agent was sent a copy. */
  delivered: boolean;
}

type Stream = grpc.ServerWritableStream<any, any>;

interface Agent {
  /** Copies to deliver, by sequence number, oldest first. */
  waiting: Map<number, Message>;
  /** Copies delivered but not acknowledged; the first lease ends first. */
  inFlight: Map<number, { message: Message; leaseEnds: number }>;
  /** Open streams. The newest one gets the messages. */
  streams: Stream[];
}

interface Verdict { accepted: boolean; reason: string }

const refused = (reason: string): Verdict => ({ accepted: false, reason });

/** Its answers have the same wording as those of the Python reference router. */
class RouterServiceImpl {
  private readonly agents = new Map<string, Agent>();
  /** Producer by message ID; null for an ACK, which must not be acknowledged. */
  private readonly producers = new Map<string, string | null>();
  private nextSeq = 1;
  private stopping = false;
  private readonly sweeper: NodeJS.Timeout;

  constructor(private readonly maxQueueSize: number, private readonly leaseMs: number) {
    this.sweeper = setInterval(() => this.sweep(), 1000).unref();
    console.log('Router service initialized');
  }

  sendMessage(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const { msg } = call.request;
    if (!msg) {
      callback({ code: grpc.status.INVALID_ARGUMENT, details: 'Message envelope required' });
      return;
    }
    msg.message_id ||= randomUUID();
    const verdict = this.route(msg);
    const line = `Message ${quoted(msg.message_id)} from ${quoted(msg.producer_id)}: ${verdict.reason}`;
    if (verdict.accepted) console.log(line);
    else console.warn(`Refused. ${line}`);
    callback(null, verdict);
  }

  private route(envelope: any): Verdict {
    if (this.stopping) return refused('Router service is shutting down');
    if (!envelope.producer_id) return refused('VALIDATION_ERROR: producer_id is empty');
    if (service.StreamIncoming.responseSerialize({ msg: envelope, seq: MAX_SEQ }).length > MAX_ITEM_BYTES) {
      return refused(`OVERSIZE_PAYLOAD: the message is over ${MAX_ITEM_BYTES} bytes`);
    }
    let recipients: string[];
    const isAck = envelope.message_type === 'ACKNOWLEDGEMENT';
    if (isAck) {
      const found = this.findAckRecipient(envelope);
      if (typeof found !== 'string') return found;
      recipients = [found];
    } else {
      recipients = [...this.agents.keys()].filter(id => id !== envelope.producer_id);
      if (recipients.length === 0) return refused('NO_ROUTE: No recipients available');
    }
    this.remember(envelope.message_id, isAck ? null : envelope.producer_id);
    const queued = this.enqueue(envelope, recipients);
    const full = recipients.length - queued;
    if (queued === 0) return refused(`BUFFER_FULL: the queues of all ${full} recipients are full`);
    return {
      accepted: true,
      reason: `Message queued for ${queued} recipients`
        + (full > 0 ? `; skipped ${full} recipients with full queues` : ''),
    };
  }

  /** The producer an ACK goes to, or why there is none. */
  private findAckRecipient(envelope: any): string | Verdict {
    const messageId = readAck(envelope)?.ack_for_message_id;
    if (!messageId) return refused('VALIDATION_ERROR: the ACK payload has no ack_for_message_id');
    const producer = this.producers.get(messageId);
    if (producer === undefined) return refused(`NO_ROUTE: the ACK is for an unknown message ID ${quoted(messageId)}`);
    if (producer === null) return refused(`VALIDATION_ERROR: message ${quoted(messageId)} is itself an ACK`);
    if (this.agents.has(producer)) return producer;
    return refused(`NO_ROUTE: the producer ${quoted(producer)} of message ${quoted(messageId)} has never opened a stream`);
  }

  private remember(messageId: string, producer: string | null): void {
    if (this.producers.has(messageId)) return;
    this.producers.set(messageId, producer);
    if (this.producers.size > MAX_REMEMBERED_PRODUCERS) {
      this.producers.delete(this.producers.keys().next().value!);
    }
  }

  /** Queue a message for each recipient that has room. Returns for how many. */
  private enqueue(envelope: any, recipients: string[]): number {
    const ttl = Number(envelope.ttl_ms ?? 0);
    const message: Message = {
      envelope, expiresAt: ttl > 0 ? Date.now() + ttl : Infinity, copies: 0, delivered: false,
    };
    const queued = recipients.filter(id => {
      const { waiting } = this.agents.get(id)!;
      if (waiting.size >= this.maxQueueSize) return false;
      waiting.set(this.nextSeq++, message);
      message.copies += 1;
      return true;
    });
    for (const id of queued) this.deliver(id);
    return queued.length;
  }

  /** Send an agent what waits for it, as far as its stream takes it. */
  private deliver(agentId: string): void {
    const agent = this.agents.get(agentId)!;
    const stream = agent.streams.at(-1);
    if (!stream) return;
    const now = Date.now();
    for (const [seq, message] of agent.waiting) {
      if (stream.writableNeedDrain || agent.inFlight.size >= MAX_IN_FLIGHT) return;
      if (message.expiresAt <= now) continue; // The next sweep reports it.
      agent.waiting.delete(seq);
      agent.inFlight.set(seq, { message, leaseEnds: now + this.leaseMs });
      message.delivered = true;
      stream.write({ msg: message.envelope, seq: String(seq) });
    }
  }

  /** End leases, drop expired messages, and deliver what waits. */
  private sweep(): void {
    const now = Date.now();
    for (const [agentId, agent] of this.agents) {
      this.returnToWaiting(agentId, now);
      for (const [seq, message] of agent.waiting) {
        if (message.expiresAt > now) continue;
        agent.waiting.delete(seq);
        message.copies -= 1;
        console.warn(`Dropped message ${quoted(message.envelope.message_id)} for ${quoted(agentId)}: ttl_expired`);
        if (message.copies === 0 && !message.delivered) this.reportExpired(message.envelope);
      }
    }
    for (const agentId of this.agents.keys()) this.deliver(agentId);
  }

  /** Make copies wait again whose lease has ended by `time`, in their old order. */
  private returnToWaiting(agentId: string, time: number): void {
    const agent = this.agents.get(agentId)!;
    const ended: [number, Message][] = [];
    for (const [seq, { message, leaseEnds }] of agent.inFlight) {
      if (leaseEnds > time) break;
      agent.inFlight.delete(seq);
      ended.push([seq, message]);
      console.log(`Delivering message ${quoted(message.envelope.message_id)} to ${quoted(agentId)} again: not acknowledged`);
    }
    if (ended.length > 0) {
      agent.waiting = new Map([...ended, ...agent.waiting].sort(([a], [b]) => a - b));
    }
  }

  /** Tell the producer that nobody received its message in time. */
  private reportExpired(envelope: any): void {
    if (envelope.message_type === 'ACKNOWLEDGEMENT' || !this.agents.has(envelope.producer_id)) return;
    const queued = this.enqueue(buildAckEnvelope({
      producer_id: 'router',
      correlation_id: envelope.correlation_id,
      ack: {
        ack_for_message_id: envelope.message_id,
        ack_stage: AckStage.FAILED,
        error_code: ErrorCode.TTL_EXPIRED,
        note: 'ttl_expired',
      },
    }), [envelope.producer_id]);
    if (queued === 0) console.warn(`The queue of ${quoted(envelope.producer_id)} is full, so it is not told`);
  }

  streamIncoming(call: Stream): void {
    const agentId: string = call.request.agent_id;
    if (!agentId) {
      call.emit('error', { code: grpc.status.INVALID_ARGUMENT, details: 'agent_id required' });
      return;
    }
    if (this.stopping) {
      call.emit('error', { code: grpc.status.UNAVAILABLE, details: 'The router is shutting down' });
      return;
    }
    console.log(`Starting message stream for agent: ${quoted(agentId)}`);
    const agent = this.agents.get(agentId) ?? { waiting: new Map(), inFlight: new Map(), streams: [] };
    this.agents.set(agentId, agent);
    agent.streams.push(call);
    call.sendMetadata(new grpc.Metadata()); // Tells the client that it is subscribed.
    call.on('drain', () => this.deliver(agentId));
    call.on('error', (error: Error) => console.warn(`Stream error for agent ${quoted(agentId)}: ${error.message}`));
    let open = true;
    const closed = () => {
      if (!open) return;
      open = false;
      console.log(`Stream ended for agent: ${quoted(agentId)}`);
      const wasCurrent = agent.streams.at(-1) === call;
      agent.streams.splice(agent.streams.indexOf(call), 1);
      if (wasCurrent) this.redeliver(agentId);
    };
    call.on('cancelled', closed);
    call.on('close', closed);
    this.redeliver(agentId);
  }

  /** Deliver again what an agent's previous stream left unacknowledged. */
  private redeliver(agentId: string): void {
    this.returnToWaiting(agentId, Infinity);
    this.deliver(agentId);
  }

  ackDelivery(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const { agent_id: agentId, seq, outcome } = call.request;
    const inFlight = this.agents.get(agentId)?.inFlight;
    // An outcome that the router does not know arrives as a number.
    const item = typeof outcome === 'string' ? inFlight?.get(Number(seq)) : undefined;
    if (item) {
      inFlight!.delete(Number(seq));
      item.message.copies -= 1;
      if (outcome === 'DELIVERY_ACK_OUTCOME_PERMANENT_FAILURE') {
        console.warn(`Agent ${quoted(agentId)} gave up on message ${quoted(item.message.envelope.message_id)}`);
      }
      this.deliver(agentId);
    }
    callback(null, { recorded: item !== undefined });
  }

  /** End all streams, so that agents reconnect elsewhere or later. */
  stop(): void {
    this.stopping = true;
    clearInterval(this.sweeper);
    const agents = [...this.agents.values()];
    const lost = agents.reduce((sum, { waiting, inFlight }) => sum + waiting.size + inFlight.size, 0);
    console.log(`Final state: ${agents.length} agents, ${this.nextSeq - 1} deliveries queued`);
    if (lost > 0) console.warn(`${lost} deliveries that no agent acknowledged are lost`);
    for (const { streams } of agents) for (const stream of [...streams]) stream.end();
  }
}

if (isMain(import.meta.url)) {
  const router = new RouterServiceImpl(
    numberFromEnv('REFERENCE_ROUTER_MAX_QUEUE_SIZE', 100, 1),
    numberFromEnv('SW4RM_DELIVERY_LEASE_SECONDS', 30, 1) * 1000,
  );
  const server = new grpc.Server();
  server.addService(service, {
    SendMessage: router.sendMessage.bind(router),
    StreamIncoming: router.streamIncoming.bind(router),
    AckDelivery: router.ackDelivery.bind(router),
  });
  addHealthService(server, [SERVICE]);
  runService({
    server, name: 'Router', port: numberFromEnv('ROUTER_PORT', 50051, 0, 65535), portSetting: 'ROUTER_PORT',
    stop: () => router.stop(),
  });
}
