import * as grpc from '@grpc/grpc-js';
import { BaseClient, ClientOptions } from '../internal/baseClient.js';
import { HitlReasonType } from '../constants/index.js';
import { ValidationError } from '../internal/errorMapping.js';

type HitlServiceClient = grpc.Client & {
  Decide(req: HitlInvocation, meta: grpc.Metadata, opts: grpc.CallOptions, cb: (err: grpc.ServiceError | null, res: HitlDecision) => void): void;
};

export interface HitlInvocation {
  reason_type: string; // enum as string from dynamic loader
  context: Uint8Array;
  proposed_actions: string[];
  priority?: number;
}

export interface HitlDecision {
  action: string;
  decision_payload?: Uint8Array;
  rationale?: string;
}

export class HITLClient extends BaseClient {
  private client: HitlServiceClient;
  constructor(opts: ClientOptions) {
    super(opts);
    this.client = this.getServiceClient<HitlServiceClient>('sw4rm.hitl.HitlService');
  }

  /**
   * Ask a person. The call fails after the client's `deadlineMs`, which is 30
   * seconds unless set: give people enough time. A failure never means approval.
   */
  async decide(inv: HitlInvocation): Promise<HitlDecision> {
    // The encoder would send an unknown name as HITL_REASON_UNSPECIFIED.
    if (typeof inv.reason_type === 'string'
        && typeof HitlReasonType[inv.reason_type as keyof typeof HitlReasonType] !== 'number') {
      throw new ValidationError(`unknown reason_type ${JSON.stringify(inv.reason_type)}`);
    }
    const meta = this.metadata();
    const opts: grpc.CallOptions = { deadline: this.deadlineFromNow() };
    return this.withRetryUnary(() => new Promise<HitlDecision>((resolve, reject) => {
      this.client.Decide(inv, meta, opts, (err, res) => {
        if (err) return reject(err);
        resolve(res);
      });
    }));
  }
}

