// What the reference services have in common: protos, health, start and stop.

import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import { realpathSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PROTO_DIR = fileURLToPath(new URL('../../../../protos', import.meta.url));

const LOADER_OPTIONS: protoLoader.Options = {
  keepCase: true, longs: String, enums: String, defaults: true, oneofs: true,
};

/** Whether `moduleUrl` is the program that Node was asked to run. */
export function isMain(moduleUrl: string): boolean {
  return process.argv[1] !== undefined && realpathSync(process.argv[1]) === fileURLToPath(moduleUrl);
}

/** The definition of a service, such as `sw4rm.router.RouterService` in `router.proto`. */
export function loadService(
  protoFile: string, serviceName: string, options: protoLoader.Options = {},
): protoLoader.ServiceDefinition {
  const definitions = protoLoader.loadSync(path.join(PROTO_DIR, protoFile), {
    ...LOADER_OPTIONS, includeDirs: [PROTO_DIR], ...options,
  });
  return definitions[serviceName] as protoLoader.ServiceDefinition;
}

/** Text from a request, in quotes and with line breaks escaped, for the log. */
export function quoted(text: unknown): string {
  const all = String(text);
  return JSON.stringify(all.length > 200 ? `${all.slice(0, 200)}...` : all);
}

/** Read a whole number of at least `minimum` from the environment, or exit. */
export function numberFromEnv(name: string, fallback: number, minimum: number, maximum = Infinity): number {
  const text = process.env[name];
  if (text === undefined || text === '') return fallback;
  const value = Number(text);
  if (Number.isInteger(value) && value >= minimum && value <= maximum) return value;
  console.error(`${name}=${quoted(text)} must be a whole number `
    + (maximum === Infinity ? `of at least ${minimum}` : `from ${minimum} to ${maximum}`));
  process.exit(1);
}

/** The standard gRPC health service, which probes and load balancers ask. */
export function addHealthService(server: grpc.Server, serviceNames: string[]): void {
  const definitions = protoLoader.fromJSON({
    nested: { grpc: { nested: { health: { nested: { v1: { nested: {
      HealthCheckRequest: { fields: { service: { type: 'string', id: 1 } } },
      HealthCheckResponse: {
        fields: { status: { type: 'ServingStatus', id: 1 } },
        nested: { ServingStatus: { values: { UNKNOWN: 0, SERVING: 1, NOT_SERVING: 2, SERVICE_UNKNOWN: 3 } } },
      },
      Health: { methods: {
        Check: { requestType: 'HealthCheckRequest', responseType: 'HealthCheckResponse', comment: '' },
      } },
    } } } } } } },
  }, LOADER_OPTIONS);
  server.addService(definitions['grpc.health.v1.Health'] as protoLoader.ServiceDefinition, {
    Check: (call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>) => {
      const { service } = call.request;
      if (service === '' || serviceNames.includes(service)) callback(null, { status: 'SERVING' });
      else callback({ code: grpc.status.NOT_FOUND, details: `unknown service ${quoted(service)}` });
    },
  });
}

/** The address to listen on: `REFERENCE_BIND_HOST`, or this machine only. */
export function listenAddress(port: number): string {
  const host = process.env.REFERENCE_BIND_HOST || '127.0.0.1';
  return host.includes(':') && !host.startsWith('[') ? `[${host}]:${port}` : `${host}:${port}`;
}

export interface ServiceStart {
  server: grpc.Server;
  /** For messages, e.g. `Router`. */
  name: string;
  port: number;
  /** The setting to name when the port cannot be used. */
  portSetting: string;
  /** End waiting calls, so that the server can finish the rest. */
  stop: () => void;
}

/**
 * Listen, then run until SIGINT or SIGTERM. Exits with status 1 if the address
 * cannot be used.
 *
 * Only this machine can connect unless `REFERENCE_BIND_HOST` says otherwise.
 * When asked to stop, the service refuses new calls and gives those in progress
 * `REFERENCE_SHUTDOWN_GRACE_SECONDS`.
 */
export function runService({ server, name, port, portSetting, stop }: ServiceStart): void {
  const graceSeconds = numberFromEnv('REFERENCE_SHUTDOWN_GRACE_SECONDS', 5, 0);
  const address = listenAddress(port);
  server.bindAsync(address, grpc.ServerCredentials.createInsecure(), (error, boundPort) => {
    if (error) {
      console.error(`${name} cannot listen on ${address}: ${error.message}\n`
        + `Set ${portSetting} to a free port, or REFERENCE_BIND_HOST to an address of this machine.`);
      process.exit(1);
    }
    console.log(`${name} service started on ${address.replace(/\d+$/, String(boundPort))}`);
  });

  let stopping = false;
  const shutDown = (signal: string) => {
    if (stopping) return;
    stopping = true;
    console.log(`\nReceived ${signal}, shutting down...`);
    stop();
    const force = setTimeout(() => {
      console.warn(`Calls still open after ${graceSeconds} s were cancelled`);
      server.forceShutdown();
      process.exit(0);
    }, graceSeconds * 1000);
    server.tryShutdown(() => {
      clearTimeout(force);
      process.exit(0);
    });
  };
  process.on('SIGINT', shutDown);
  process.on('SIGTERM', shutDown);
}
