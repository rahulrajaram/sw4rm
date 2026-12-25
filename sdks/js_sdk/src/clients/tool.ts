import * as grpc from '@grpc/grpc-js';
import { BaseClient, ClientOptions } from '../internal/baseClient.js';
import { ErrorCode, Sw4rmError } from '../internal/errorMapping.js';
import { durationToMs } from '../internal/time.js';

type ToolServiceClient = grpc.Client & {
  Call(req: ToolCall, meta: grpc.Metadata, opts: grpc.CallOptions, cb: (err: grpc.ServiceError | null, res: ToolFrame) => void): void;
  CallStream(req: ToolCall, meta: grpc.Metadata, opts: grpc.CallOptions): grpc.ClientReadableStream<ToolFrame>;
  Cancel(req: ToolCall, meta: grpc.Metadata, opts: grpc.CallOptions, cb: (err: grpc.ServiceError | null, res: ToolError) => void): void;
};

export interface ExecutionPolicy {
  timeout?: { seconds: number | string; nanos?: number };
  max_retries?: number;
  backoff?: string;
  worktree_required?: boolean;
  network_policy?: string;
  privilege_level?: string;
  budget_cpu_ms?: string | number;
  budget_wall_ms?: string | number;
}

export interface ToolCall {
  call_id: string;
  tool_name: string;
  provider_id?: string;
  content_type: string;
  args: Uint8Array;
  policy?: ExecutionPolicy;
  stream?: boolean;
}

export interface ToolFrame {
  call_id: string;
  frame_no: string | number;
  final: boolean;
  content_type: string;
  data: Uint8Array;
  summary?: Uint8Array;
}

export interface ToolError { call_id: string; error_code?: string; message?: string }

/** Make a stream of frames fail at its end if frames are missing or repeated. */
function requireComplete(
  stream: grpc.ClientReadableStream<ToolFrame>,
): grpc.ClientReadableStream<ToolFrame> {
  let problem = 'without its final frame';
  let last: bigint | undefined;
  let failed = false;
  // Watching `data` would start the stream before the caller is ready for it.
  const push = stream.push.bind(stream);
  stream.push = (frame: ToolFrame | null, encoding?: BufferEncoding) => {
    if (frame) {
      const number = BigInt(frame.frame_no);
      if (last !== undefined && number !== last + 1n) {
        failed = true;
        problem = `with frame ${number} after frame ${last}`;
      } else if (frame.final && !failed) {
        problem = '';
      }
      last = number;
    }
    return push(frame, encoding);
  };
  stream.on('status', (status: grpc.StatusObject) => {
    // gRPC reports any other status as an error itself.
    if (status.code !== grpc.status.OK) problem = '';
  });
  stream.on('end', () => {
    if (problem) stream.emit('error', new Sw4rmError(`tool stream ended ${problem}`, ErrorCode.PARTIAL_DELIVERY));
  });
  return stream;
}

export class ToolClient extends BaseClient {
  private client: ToolServiceClient;
  private getWorktreeState?: () => { state: string };

  constructor(opts: ClientOptions, deps?: { getWorktreeState?: () => { state: string } }) {
    super(opts);
    this.client = this.getServiceClient<ToolServiceClient>('sw4rm.tool.ToolService');
    this.getWorktreeState = deps?.getWorktreeState;
  }

  private ensureWorktreeIfNeeded(call: ToolCall) {
    const need = call.policy?.worktree_required;
    if (!need) return;
    const st = this.getWorktreeState?.();
    if (!st || st.state === 'UNBOUND' || st.state === 'BIND_FAILED') {
      throw new Sw4rmError('worktree_not_bound', 6); // VALIDATION_ERROR
    }
  }

  /**
   * Run a tool and return its result.
   *
   * `policy.timeout` limits each attempt, in place of the client's `deadlineMs`
   * for all of them.
   * The tool runs once unless `policy.max_retries` allows more; then a lost
   * answer can make it run again. The provider applies the rest of the policy.
   */
  async call(call: ToolCall): Promise<ToolFrame> {
    this.ensureWorktreeIfNeeded(call);
    const meta = this.metadata();
    const timeoutMs = durationToMs(call.policy?.timeout);
    const forAll = Date.now() + this.deadlineMs;
    return this.withRetryUnary(() => new Promise<ToolFrame>((resolve, reject) => {
      this.client.Call(call, meta, { deadline: timeoutMs ? Date.now() + timeoutMs : forAll }, (err, res) => {
        if (err) return reject(err);
        resolve(res);
      });
    }), undefined, undefined, 1 + (call.policy?.max_retries ?? 0), timeoutMs ? Infinity : forAll);
  }

  /**
   * Run a tool that answers in several frames.
   *
   * The stream has no time limit unless `policy.timeout` sets one. It emits an
   * error if it ends without a final frame, or a frame was lost or repeated.
   */
  callStream(call: ToolCall, meta?: grpc.Metadata): grpc.ClientReadableStream<ToolFrame> {
    this.ensureWorktreeIfNeeded(call);
    const m = this.metadata(meta);
    const timeoutMs = durationToMs(call.policy?.timeout);
    const options = timeoutMs ? { deadline: Date.now() + timeoutMs } : {};
    return requireComplete(this.client.CallStream(call, m, options));
  }

  async cancel(call: ToolCall): Promise<ToolError> {
    const meta = this.metadata();
    const opts: grpc.CallOptions = { deadline: this.deadlineFromNow() };
    return this.withRetryUnary(() => new Promise<ToolError>((resolve, reject) => {
      this.client.Cancel(call, meta, opts, (err, res) => {
        if (err) return reject(err);
        resolve(res);
      });
    }));
  }
}

