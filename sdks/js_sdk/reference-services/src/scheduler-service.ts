#!/usr/bin/env tsx

import * as grpc from '@grpc/grpc-js';
import { onShutdown } from './shutdown.ts';
import { readFileSync } from 'fs';
import { join, dirname } from 'path';
import { fileURLToPath } from 'url';

// Load the scheduler proto definitions  
import protoLoader from '@grpc/proto-loader';
import path from 'node:path';
import { createClaudeRunner } from '../agents/claude_cli.ts';
import { dispatchRunCommands } from '../agents/run_policy.ts';

// SDK clients and helpers
import {
  RegistryClient, RouterClient, buildEnvelope, createResilientIncomingStream, MessageType, type ResilientStream,
} from '@sw4rm/js-sdk';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

const schedulerProtoPath = join(__dirname, '../../../../protos/scheduler.proto');
const commonProtoPath = join(__dirname, '../../../../protos/common.proto');

interface TaskInfo {
  task_id: string;
  agent_id: string;
  priority: number;
  params: Buffer;
  content_type: string;
  scope: string;
  submitted_at: number;
}

interface ActivityEntry {
  task_id: string;
  repo_id: string;
  worktree_id: string;
  branch: string;
  description: string;
  timestamp: string;
}

class SchedulerServiceImpl {
  private tasks = new Map<string, TaskInfo>();
  private activityBuffer = new Map<string, ActivityEntry[]>();

  constructor() {
    console.log('Scheduler service initialized');
  }

  submitTask(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    const task_id = request.task_id || this.generateUUID();
    const current_time = Date.now();

    const taskInfo: TaskInfo = {
      task_id,
      agent_id: request.agent_id || '',
      priority: request.priority || 0,
      params: request.params || Buffer.alloc(0),
      content_type: request.content_type || '',
      scope: request.scope || '',
      submitted_at: current_time
    };

    this.tasks.set(task_id, taskInfo);
    console.log(`Submitted task ${task_id} for agent ${request.agent_id}`);

    callback(null, {
      accepted: true,
      reason: `Task ${task_id} submitted successfully`
    });
  }

  requestPreemption(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    console.log(`Preemption requested for task ${request.task_id} (agent ${request.agent_id}): ${request.reason}`);
    
    // For this simple implementation, we'll just acknowledge the preemption
    callback(null, { enqueued: true });
  }

  shutdownAgent(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    console.log(`Shutdown requested for agent ${request.agent_id}`);
    
    // Remove all tasks for this agent
    const tasksToRemove: string[] = [];
    for (const [task_id, taskInfo] of this.tasks.entries()) {
      if (taskInfo.agent_id === request.agent_id) {
        tasksToRemove.push(task_id);
      }
    }
    
    for (const task_id of tasksToRemove) {
      this.tasks.delete(task_id);
    }
    
    // Clear activity buffer for this agent
    this.activityBuffer.delete(request.agent_id);
    
    callback(null, { ok: true });
  }

  pollActivityBuffer(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    console.debug(`Polling activity buffer for agent ${request.agent_id}`);
    
    const entries = this.activityBuffer.get(request.agent_id) || [];
    callback(null, { entries });
  }

  purgeActivity(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    console.debug(`Purging activity for agent ${request.agent_id}, tasks:`, request.task_ids);
    
    const currentEntries = this.activityBuffer.get(request.agent_id) || [];
    let purgedCount = 0;
    
    if (request.task_ids.length === 0) {
      // Clear all entries
      purgedCount = currentEntries.length;
      this.activityBuffer.set(request.agent_id, []);
    } else {
      // Remove specific tasks
      const initialLength = currentEntries.length;
      const filteredEntries = currentEntries.filter(entry => 
        !request.task_ids.includes(entry.task_id)
      );
      this.activityBuffer.set(request.agent_id, filteredEntries);
      purgedCount = initialLength - filteredEntries.length;
    }
    
    callback(null, { purged: purgedCount });
  }

  private generateUUID(): string {
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function(c) {
      const r = Math.random() * 16 | 0;
      const v = c === 'x' ? r : (r & 0x3 | 0x8);
      return v.toString(16);
    });
  }

  getStatus(): any {
    return {
      active_tasks: Array.from(this.tasks.keys()),
      total_tasks: this.tasks.size,
      agents_with_activity: Array.from(this.activityBuffer.keys())
    };
  }
}

let controlStream: ResilientStream | undefined;

async function serve(): Promise<void> {
  console.log('🚀 Starting SW4RM Scheduler Service (JavaScript)');
  console.log('================================================');

  const server = new grpc.Server();
  const schedulerService = new SchedulerServiceImpl();

  try {
    // Load the proto definition
    const packageDefinition = protoLoader.loadSync([schedulerProtoPath, commonProtoPath], {
      keepCase: true,
      longs: String,
      enums: String,
      defaults: true,
      oneofs: true
    });
    
    const proto = grpc.loadPackageDefinition(packageDefinition) as any;
    
    // Add the scheduler service
    server.addService(proto.sw4rm.scheduler.SchedulerService.service, {
      SubmitTask: schedulerService.submitTask.bind(schedulerService),
      RequestPreemption: schedulerService.requestPreemption.bind(schedulerService),
      ShutdownAgent: schedulerService.shutdownAgent.bind(schedulerService),
      PollActivityBuffer: schedulerService.pollActivityBuffer.bind(schedulerService),
      PurgeActivity: schedulerService.purgeActivity.bind(schedulerService)
    });
  } catch (error) {
    console.warn('Could not load scheduler proto, using mock implementation');
  }

  const port = parseInt(process.env.SCHEDULER_PORT || '50053', 10);
  const addr = `0.0.0.0:${port}`;
  
  server.bindAsync(addr, grpc.ServerCredentials.createInsecure(), (err, port) => {
    if (err) {
      console.error('Failed to bind server:', err);
      return;
    }
    
    console.log(`⏱️  Scheduler service started on ${addr}`);
    server.start();
  });

  // Handle graceful shutdown
  onShutdown(() => {
    const status = schedulerService.getStatus();
    console.log('Final state:', status);
    controlStream?.stop();
    server.forceShutdown();
  });

  // Kick off CONTROL orchestrator (non-blocking)
  orchestrateControlFlow().catch(err => console.error('scheduler control loop error:', err));
}

if (import.meta.url === `file://${process.argv[1]}`) {
  serve().catch(console.error);
}

// ---- CONTROL orchestration below ----

const DEMO_ROOT = path.resolve(path.join(__dirname, '..', 'agents'));
const SCHED_SESSION_FILE = path.join(DEMO_ROOT, '.scheduler_session_id');

const runClaudeStreamJson = createClaudeRunner({
  sessionFile: SCHED_SESSION_FILE,
  log: (message) => console.log(`[scheduler] ${message}`),
  logError: (message) => console.error(`[scheduler] ${message}`),
});

async function orchestrateControlFlow(): Promise<void> {
  // Create clients
  const ROUTER_HOST = process.env.ROUTER_HOST || 'localhost';
  const ROUTER_PORT = Number(process.env.ROUTER_PORT || '50051');
  const REGISTRY_HOST = process.env.REGISTRY_HOST || 'localhost';
  const REGISTRY_PORT = Number(process.env.REGISTRY_PORT || '50052');
  const router = new RouterClient({ address: `${ROUTER_HOST}:${ROUTER_PORT}` });
  const registry = new RegistryClient({ address: `${REGISTRY_HOST}:${REGISTRY_PORT}` });

  const agentId = 'scheduler';
  try {
    await registry.registerAgent({
      agent_id: agentId,
      name: 'Scheduler',
      description: 'CONTROL orchestrator',
      capabilities: ['scheduler'],
      communication_class: 'COMMUNICATION_CLASS_UNSPECIFIED',
      modalities_supported: [],
      reasoning_connectors: [],
    });
  } catch {}

  // Heartbeats
  setInterval(() => { registry.heartbeat(agentId, 'AGENT_STATE_UNSPECIFIED', { role: 'scheduler' }).catch(()=>{}); }, 30_000);

  console.log('[scheduler] waiting for CONTROL...');
  const stream = createResilientIncomingStream(router, agentId);
  controlStream = stream;
  stream.on('data', async (item: any) => {
    try {
      const msg = item?.msg; if (!msg) return;
      if (String(msg.content_type) !== 'application/vnd.sw4rm.scheduler.command+json;v=1') return;
      const body = JSON.parse(Buffer.from(msg.payload || new Uint8Array()).toString('utf8'));
      const stage: string = body?.stage || '';
      const params: any = body?.params || body?.input || {};
      const corr: string = String(msg.correlation_id || '');

      if (stage === 'prompt' || stage === 'plan') {
        const userText = String(params?.prompt || '');
        const planObj = await runClaudeStreamJson(userText);
        const backendPrompt = typeof planObj?.backend === 'string' ? planObj.backend : '';
        const frontendPrompt = typeof planObj?.frontend === 'string' ? planObj.frontend : '';
        if (!backendPrompt && !frontendPrompt) {
          console.warn('[scheduler] plan parse produced no prompts');
          return;
        }
        // Fan-out generate
        const mk = (to: string, prompt: string) => ({ schema_version: 1, to, stage: 'generate', params: { prompt } });
        const send = async (to: string, cmd: any) => {
          const env = buildEnvelope({
            producer_id: agentId, message_type: MessageType.CONTROL,
            content_type: 'application/vnd.sw4rm.scheduler.command+json;v=1',
            payload: Buffer.from(JSON.stringify(cmd), 'utf-8'), correlation_id: corr,
          });
          await router.sendMessage(env).catch(()=>{});
        };
        if (backendPrompt) await send('backend', mk('backend', backendPrompt));
        if (frontendPrompt) await send('frontend', mk('frontend', frontendPrompt));
        console.log('[scheduler] dispatched generate to agents');
      } else if (stage === 'run') {
        // Campaign R2: commands are validated argv arrays; the caller's
        // params.commands pass-through must survive the same allowlist.
        let commands = params?.commands;
        if (!commands) {
          // Ask LLM for canonical commands JSON ONLY {"commands": { backend:{run_cmd}, frontend:{run_cmd} }}
          const guidance = params?.prompt || '';
          const runPrompt =
            'Return JSON ONLY as {"commands": { backend: { run_cmd }, frontend: { run_cmd } } }.' +
            'Execution cwd for agents is ./generated_app. Single program + arguments only (no shell compounds, no cd). ' +
            'Backend example: "python3 backend/server.py"; Frontend example: "python3 -m http.server 5173 --directory frontend".\n\n' +
            (guidance ? `Guidance: ${JSON.stringify(guidance)}` : '');
          const runObj = await runClaudeStreamJson(runPrompt);
          commands = runObj?.commands;
        }
        if (!commands) { console.warn('[scheduler] no commands derived for run'); return; }
        const send = async (to: string, cmd: any) => {
          const env = buildEnvelope({
            producer_id: agentId, message_type: MessageType.CONTROL,
            content_type: 'application/vnd.sw4rm.scheduler.command+json;v=1',
            payload: Buffer.from(JSON.stringify(cmd), 'utf-8'), correlation_id: corr,
          });
          await router.sendMessage(env).catch(()=>{});
        };
        const errors = await dispatchRunCommands(commands, send);
        if (Object.keys(errors).length > 0) {
          console.warn('[scheduler] run command rejected by allowlist:', errors);
          return;
        }
        console.log('[scheduler] dispatched run commands to agents');
      }
    } catch (e: any) {
      console.warn('[scheduler] control handling error:', e?.message || e);
    }
  });
  stream.on('reconnecting', (_nextDelay, err) => {
    console.warn(`[scheduler] stream ended (${err?.message ?? 'closed by the router'}); reconnecting`);
  });
}
