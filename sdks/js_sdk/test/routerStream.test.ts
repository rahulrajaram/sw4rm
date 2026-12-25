import { afterEach, describe, it, expect, vi } from 'vitest';
import { EventEmitter, once } from 'node:events';
import { createResilientIncomingStream, type ResilientStream } from '../src/runtime/streams.js';
import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import path from 'node:path';
import { connect, createServer, type AddressInfo, type Socket } from 'node:net';
import { fileURLToPath } from 'node:url';
import { ProtocolClient } from '../src/clients/protocol.js';
import { RouterClient } from '../src/clients/router.js';

class FakeRouter {
  calls = 0;
  streamIncoming() {
    this.calls++;
    const emitter = new EventEmitter();
    // First call errors, second call emits data
    if (this.calls === 1) {
      setTimeout(() => emitter.emit('error', new Error('boom')), 5);
    } else {
      setTimeout(() => emitter.emit('data', { msg: { message_id: 'm1' } }), 10);
    }
    // minimal API surface used by consumer
    // @ts-expect-error compatible enough for test
    return emitter;
  }
}

describe('createResilientIncomingStream', () => {
  it('reconnects on error and emits data', async () => {
    const router = new FakeRouter() as any;
    const emitter = createResilientIncomingStream(router, 'agent-1', { initialBackoffMs: 1, maxBackoffMs: 2 });
    let reconnected = false;
    let gotData = false;
    emitter.on('reconnecting', () => { reconnected = true; });
    await new Promise<void>((resolve) => {
      emitter.on('data', (_: any) => { gotData = true; resolve(); });
    });
    expect(reconnected).toBe(true);
    expect(gotData).toBe(true);
  });
});

describe('a router that goes away and comes back', () => {
  const protos = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../protos');
  const service = protoLoader.loadSync(path.join(protos, 'router.proto'), {
    keepCase: true, includeDirs: [protos],
  })['sw4rm.router.RouterService'] as grpc.ServiceDefinition;

  let server: grpc.Server | undefined;
  let stream: ResilientStream | undefined;
  let streams: grpc.ServerWritableStream<any, any>[] = [];
  afterEach(() => {
    stream?.stop();
    server?.forceShutdown();
    streams = [];
  });

  /** Start a router that sends `id` on each new stream. */
  async function startRouter(id: string, port = 0): Promise<number> {
    server = new grpc.Server();
    server.addService(service, {
      StreamIncoming(call: grpc.ServerWritableStream<any, any>) {
        streams.push(call);
        call.write({ msg: { message_id: id }, seq: '1' });
      },
    });
    return new Promise((resolve, reject) => {
      server!.bindAsync(`127.0.0.1:${port}`, grpc.ServerCredentials.createInsecure(), (error, bound) =>
        error ? reject(error) : resolve(bound));
    });
  }

  const nextId = async () => (await once(stream!, 'data'))[0].msg.message_id;

  it('gives a ProtocolClient stream no deadline', async () => {
    const client = new ProtocolClient({ address: `127.0.0.1:${await startRouter('first')}`, deadlineMs: 200 });
    const open = client.stream('/sw4rm.router.RouterService/StreamIncoming', { agent_id: 'agent' });
    const failure = vi.fn();
    open.on('error', failure);
    await once(open, 'data');
    await new Promise((resolve) => { setTimeout(resolve, 600); });
    expect(failure).not.toHaveBeenCalled();
    open.cancel();
    client.close();
  });

  it('reconnects each time, with one stream, and starts its delays afresh', async () => {
    const port = await startRouter('first');
    stream = createResilientIncomingStream(
      new RouterClient({ address: `127.0.0.1:${port}` }), 'agent', { initialBackoffMs: 20, maxBackoffMs: 100 },
    );
    const nextDelays: number[] = [];
    stream.on('reconnecting', (nextDelay) => { nextDelays.push(nextDelay); });
    expect(await nextId()).toBe('first');

    for (const id of ['second', 'third']) {
      server!.forceShutdown();
      streams = [];
      nextDelays.length = 0;
      while (nextDelays.length < 4) await once(stream, 'reconnecting');
      expect(nextDelays.slice(0, 4)).toEqual([40, 80, 100, 100]);
      const received = nextId();
      await startRouter(id, port);
      expect(await received).toBe(id);
    }
    expect(streams).toHaveLength(1);

    streams[0].end(); // The router closes the stream but stays up.
    expect(await nextId()).toBe('third');
    expect(streams).toHaveLength(2);
  }, 30_000);

  it('reconnects when the connection goes silent', async () => {
    const port = await startRouter('first');
    const sockets: Socket[] = [];
    const network = createServer((client) => {
      const upstream = connect(port, '127.0.0.1');
      client.pipe(upstream);
      upstream.pipe(client);
      for (const socket of [client, upstream]) socket.on('error', () => undefined);
      sockets.push(client, upstream);
    }).listen(0, '127.0.0.1');
    try {
      await once(network, 'listening');
      const address = `127.0.0.1:${(network.address() as AddressInfo).port}`;
      stream = createResilientIncomingStream(
        new RouterClient({ address, streamKeepaliveMs: 200 }), 'agent', { initialBackoffMs: 20 });
      expect(await nextId()).toBe('first');

      // Packets vanish from now on, and nobody closes the connection.
      for (const socket of sockets) socket.unpipe().pause();
      const received = nextId();
      const [, error] = await once(stream, 'reconnecting');
      expect(error).toMatchObject({ code: grpc.status.UNAVAILABLE });
      expect(await received).toBe('first');
    } finally {
      for (const socket of sockets) socket.destroy();
      network.close();
    }
  }, 40_000);

  it('stays stopped, whether connected or waiting to reconnect', async () => {
    const port = await startRouter('only');
    const router = new RouterClient({ address: `127.0.0.1:${port}` });
    stream = createResilientIncomingStream(router, 'agent', { initialBackoffMs: 20 });
    await nextId();
    const closed = once(streams[0], 'cancelled');
    stream.stop();
    await closed;

    stream = createResilientIncomingStream(router, 'agent', { initialBackoffMs: 20 });
    await nextId();
    const reconnecting = vi.fn();
    stream.on('reconnecting', reconnecting);
    streams[1].end();
    await once(streams[1], 'finish');
    stream.stop();
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(reconnecting).not.toHaveBeenCalled();
    expect(streams).toHaveLength(2);
  });
});

describe('Router delivery ACK wire contract', () => {
  it('round-trips StreamItem.seq losslessly and acknowledges by seq', async () => {
    const here = path.dirname(fileURLToPath(import.meta.url));
    const protos = path.resolve(here, '../../../protos');
    const definition = protoLoader.loadSync(
      [path.join(protos, 'common.proto'), path.join(protos, 'router.proto')],
      { keepCase: true, longs: String, enums: String, defaults: true, oneofs: true, includeDirs: [protos] },
    );
    const loaded = grpc.loadPackageDefinition(definition) as any;
    const server = new grpc.Server();
    let ackRequest: any;
    let streamCall: grpc.ServerWritableStream<any, any> | undefined;
    server.addService(loaded.sw4rm.router.RouterService.service, {
      StreamIncoming(call: grpc.ServerWritableStream<any, any>) {
        streamCall = call;
        call.write({
          msg: { message_id: 'wire-message', producer_id: 'producer', message_type: 2, payload: Buffer.from('hello') },
          seq: '9007199254740993',
        });
      },
      AckDelivery(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>) {
        ackRequest = call.request;
        callback(null, { recorded: true });
      },
    });

    const port = await new Promise<number>((resolve, reject) => {
      server.bindAsync('127.0.0.1:0', grpc.ServerCredentials.createInsecure(), (error, boundPort) => {
        if (error) reject(error);
        else resolve(boundPort);
      });
    });
    const router = new RouterClient({ address: `127.0.0.1:${port}`, deadlineMs: 2_000 });
    const stream = router.streamIncoming('consumer');
    const item = await new Promise<any>((resolve, reject) => {
      stream.once('data', resolve);
      stream.once('error', reject);
    });
    expect(item.seq).toBe('9007199254740993');
    // StreamItem.msg is the WIRE shape: enums decode to their names and
    // uint64s to decimal strings, never the numeric construction types.
    expect(item.msg.message_type).toBe('DATA');
    expect(typeof item.msg.message_type).toBe('string');
    expect(item.msg.state).toBe('ENVELOPE_STATE_UNSPECIFIED');
    expect(item.msg.sequence_number).toBe('0');
    expect(item.msg.retry_count).toBe(0);
    expect(item.msg.producer_id).toBe('producer');
    const ack = await router.ackStreamItem('consumer', item, true);
    expect(ack).toEqual({ recorded: true });
    expect(ackRequest).toMatchObject({
      agent_id: 'consumer',
      seq: '9007199254740993',
      message_id: 'wire-message',
      outcome: 'DELIVERY_ACK_OUTCOME_PERMANENT_FAILURE',
    });
    streamCall?.end();
    stream.cancel();
    await new Promise<void>((resolve) => server.tryShutdown(() => resolve()));
  });
});


describe('delivery sequence validation', () => {
  it('rejects rounded numeric sequences and values outside signed int64', async () => {
    const router = new RouterClient({ address: '127.0.0.1:1' });
    for (const seq of [Number.MAX_SAFE_INTEGER + 1, '9223372036854775808', '-1', '1.5']) {
      await expect(router.ackDelivery('consumer', seq)).rejects.toThrow(TypeError);
    }
  });
});

describe('a router without delivery acknowledgements', () => {
  it('is reported once and does not stop the consumer', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const router = new RouterClient({ address: '127.0.0.1:1' });
    const item = { seq: '0', msg: { message_id: 'm' } } as Parameters<RouterClient['ackStreamItem']>[1];
    expect(await router.ackStreamItem('a', item)).toEqual({ recorded: false });
    expect(await router.ackStreamItem('a', item)).toEqual({ recorded: false });
    expect(warn).toHaveBeenCalledOnce();
    expect(warn.mock.calls[0][0]).toMatch(/Upgrade the router/);

    // One that sends sequence numbers but has no such RPC.
    const server = new grpc.Server();
    const port = await new Promise<number>((resolve, reject) => {
      server.bindAsync('127.0.0.1:0', grpc.ServerCredentials.createInsecure(), (error, bound) =>
        error ? reject(error) : resolve(bound));
    });
    try {
      const other = new RouterClient({ address: `127.0.0.1:${port}` });
      expect(await other.ackDelivery('a', 5)).toEqual({ recorded: false });
      expect(warn.mock.calls.filter(([text]) => /Upgrade the router/.test(text))).toHaveLength(2);
    } finally {
      await new Promise<void>((resolve) => server.tryShutdown(() => resolve()));
      warn.mockRestore();
    }
  });

  it('is not assumed because of a bad agent ID', () => {
    const router = new RouterClient({ address: '127.0.0.1:1' });
    expect(() => router.streamIncoming('')).toThrow(/agent_id/);
  });
});
