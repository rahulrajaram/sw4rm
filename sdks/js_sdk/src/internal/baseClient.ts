// Base gRPC client with metadata, deadlines, and simple retry
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import { clientTarget } from './address.js';
import { mapGrpcStatusToErrorCode, Sw4rmError } from './errorMapping.js';
import { ErrorCodeMapper, GrpcErrorInfo } from './errorMapper.js';
import { InterceptorChain, UnaryContext, timingInterceptor, loggingInterceptor } from './interceptors.js';
import { uuidv4 } from './ids.js';

export interface RetryPolicy {
  maxAttempts: number; // includes initial
  initialBackoffMs: number;
  maxBackoffMs: number;
  multiplier: number; // exponential factor
}

export interface ClientOptions {
  address: string; // host:port; an http:// prefix is removed and https:// is refused
  deadlineMs?: number; // for a whole call with its retries; default 30000
  /**
   * Retry unary calls that failed for a passing reason. Without it nothing is
   * retried. Tool calls ignore it: their own policy has `max_retries`.
   */
  retry?: RetryPolicy;
  /**
   * How often to check, while a call or stream is open, that the server still
   * answers; default 310000. Without an answer within 20 seconds, open streams
   * fail. gRPC servers by default close connections that check more often than
   * every five minutes. 0 turns the check off.
   */
  streamKeepaliveMs?: number;
  userAgent?: string;
  interceptors?: (chain: InterceptorChain) => void;
  errorMapper?: (m: ErrorCodeMapper) => void;
}

/** Failures that may pass, as listed in sdks/docs/OPERATIONAL_CONTRACTS.md, section 3.2. */
const RETRYABLE: ReadonlySet<unknown> = new Set([
  grpc.status.UNAVAILABLE, grpc.status.DEADLINE_EXCEEDED, grpc.status.RESOURCE_EXHAUSTED, grpc.status.ABORTED,
]);

const channelOptions: grpc.ChannelOptions = {
  // gRPC would wait up to two minutes before it tries a restarted server again.
  'grpc.max_reconnect_backoff_ms': 8000,
  // Servers refuse larger messages by default. Sending one anyway can fill the
  // connection's memory, and then every later call to that server fails too.
  'grpc.max_send_message_length': 4 * 1024 * 1024,
  'grpc.keepalive_timeout_ms': 20_000,
};

export class BaseClient {
  protected readonly address: string;
  protected readonly deadlineMs: number;
  protected readonly retry: RetryPolicy;
  protected readonly userAgent: string;
  private readonly streamKeepaliveMs: number;
  private readonly pkgDef: protoLoader.PackageDefinition;
  private readonly root: any;
  protected readonly interceptors = new InterceptorChain();
  protected readonly errorMapper = new ErrorCodeMapper();

  constructor(opts: ClientOptions) {
    this.address = clientTarget(opts.address);
    this.deadlineMs = opts.deadlineMs ?? 30000;
    this.retry = opts.retry ?? { maxAttempts: 1, initialBackoffMs: 200, maxBackoffMs: 2000, multiplier: 2 };
    this.streamKeepaliveMs = opts.streamKeepaliveMs ?? 310_000;
    this.userAgent = opts.userAgent ?? 'sw4rm-js-sdk/0.1';

    const __filename = fileURLToPath(import.meta.url);
    const __dirname = path.dirname(__filename);

    // Resolve protos directory - try multiple locations for dev vs npm package
    const protosDir = this.resolveProtosDir(__dirname);

    const loaderOpts: protoLoader.Options = {
      keepCase: true,
      longs: String,
      enums: String,
      defaults: true,
      oneofs: true,
      includeDirs: [protosDir],
    };
    this.pkgDef = protoLoader.loadSync([
      'common.proto',
      'registry.proto',
      'router.proto',
      'scheduler.proto',
      'scheduler_policy.proto',
      'hitl.proto',
      'worktree.proto',
      'tool.proto',
      'connector.proto',
      'negotiation.proto',
      'negotiation_room.proto',
      'reasoning.proto',
      'logging.proto',
      'policy.proto',
      'activity.proto',
      'handoff.proto',
      'workflow.proto',
    ], loaderOpts);
    this.root = grpc.loadPackageDefinition(this.pkgDef);
    // Default interceptors: timing + error logging; caller can add more
    this.interceptors.use(timingInterceptor());
    this.interceptors.use(loggingInterceptor());
    if (opts.interceptors) opts.interceptors(this.interceptors);
    if (opts.errorMapper) opts.errorMapper(this.errorMapper);
  }

  /**
   * Resolves the protos directory, checking multiple locations:
   * 1. npm package: ./protos relative to package root
   * 2. Monorepo dev: ../../../../protos relative to this file
   */
  private resolveProtosDir(dirname: string): string {
    // Candidate paths in order of preference
    const candidates = [
      // npm package structure: node_modules/@sw4rm/js-sdk/protos
      path.resolve(dirname, '../../protos'),
      // Alternative npm structure: dist/esm/internal -> protos
      path.resolve(dirname, '../../../protos'),
      // Monorepo development: sdks/js_sdk/src/internal -> protos
      path.resolve(dirname, '../../../../protos'),
    ];

    for (const candidate of candidates) {
      if (fs.existsSync(candidate) && fs.existsSync(path.join(candidate, 'common.proto'))) {
        return candidate;
      }
    }

    // Fallback to monorepo path (will error at load time if not found)
    return candidates[candidates.length - 1];
  }

  protected channelCredentials(): grpc.ChannelCredentials {
    return grpc.credentials.createInsecure(); // hook for mTLS later
  }

  protected metadata(base?: grpc.Metadata): grpc.Metadata {
    const md = base ? base.clone() : new grpc.Metadata();
    // Correlation will often also be carried in envelopes; still useful at transport level
    if (!md.get('user-agent').length) md.set('user-agent', this.userAgent);
    if (!md.get('x-correlation-id').length) md.set('x-correlation-id', uuidv4());
    return md;
  }

  protected deadlineFromNow(): Date {
    return new Date(Date.now() + this.deadlineMs);
  }

  // Resolve a service client by its fully-qualified name (e.g., 'sw4rm.router.RouterService')
  protected getServiceClient<T = any>(fqn: string): T {
    const parts = fqn.split('.');
    let ns: any = this.root;
    for (const p of parts) {
      ns = ns?.[p];
      if (!ns) throw new Error(`Service not found: ${fqn}`);
    }
    const ServiceCtor = ns as unknown as grpc.ServiceClientConstructor;
    return new ServiceCtor(this.address, this.channelCredentials(), {
      ...channelOptions, 'grpc.keepalive_time_ms': this.streamKeepaliveMs,
    }) as unknown as T;
  }

  protected async withRetryUnary<Res>(
    fn: () => Promise<Res>, methodName = 'unknown', mdForCtx?: grpc.Metadata, maxAttempts = this.retry.maxAttempts,
  ): Promise<Res> {
    // Callers pass the same deadline to every attempt.
    const deadline = Date.now() + this.deadlineMs;
    let attempt = 0;
    let backoff = this.retry.initialBackoffMs;
    for (;;) {
      try {
        const mdMap = new Map<string, string>();
        if (mdForCtx?.getMap) {
          const rawMap = mdForCtx.getMap();
          for (const [k, v] of Object.entries(rawMap)) {
            mdMap.set(k, typeof v === 'string' ? v : String(v));
          }
        }
        const ctx: UnaryContext = { method: methodName, metadata: mdMap, startTime: Date.now() };
        this.interceptors.runRequest(ctx);
        const res = await fn();
        this.interceptors.runResponse(ctx, { ok: true, durationMs: Date.now() - ctx.startTime });
        return res;
      } catch (e: any) {
        attempt++;
        const status = typeof e?.code === 'number' ? e.code : undefined;
        if (attempt >= maxAttempts || !RETRYABLE.has(status) || Date.now() + backoff >= deadline) {
          const info: GrpcErrorInfo = { status, message: e?.message, details: e?.details };
          const mapped = this.errorMapper.map(info, (s?: number) => mapGrpcStatusToErrorCode(s ?? -1));
          const err = new Sw4rmError(
            e?.details || e?.message || 'gRPC call failed',
            mapped,
            { grpcStatus: status, details: e?.details || e?.message }
          );
          const mdMap = new Map<string, string>();
        if (mdForCtx?.getMap) {
          const rawMap = mdForCtx.getMap();
          for (const [k, v] of Object.entries(rawMap)) {
            mdMap.set(k, typeof v === 'string' ? v : String(v));
          }
        }
        const ctx: UnaryContext = { method: methodName, metadata: mdMap, startTime: Date.now() };
          this.interceptors.runResponse(ctx, { ok: false, error: err, durationMs: 0 });
          throw err;
        }
        await new Promise(r => setTimeout(r, backoff));
        backoff = Math.min(this.retry.maxBackoffMs, Math.floor(backoff * this.retry.multiplier));
      }
    }
  }
}
