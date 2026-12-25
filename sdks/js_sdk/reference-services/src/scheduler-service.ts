#!/usr/bin/env tsx

import * as grpc from '@grpc/grpc-js';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { createClaudeRunner } from '../agents/claude_cli.ts';
import { ALLOW_LLM_VARIABLE, dispatchRunCommands, isLlmAllowed } from '../agents/run_policy.ts';
import { addHealthService, isMain, loadService, numberFromEnv, quoted, runService } from './service.ts';

// SDK clients and helpers
import {
  RegistryClient, RouterClient, buildEnvelope, createResilientIncomingStream, MessageType, type ResilientStream,
} from '../../src/index.ts';

const SERVICE = 'sw4rm.scheduler.SchedulerService';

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

    if (request.priority < -19 || request.priority > 20) {
      callback(null, {
        accepted: false,
        reason: `VALIDATION_ERROR: priority ${request.priority} is not from -19 (highest) to 20 (lowest)`,
      });
      return;
    }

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
    console.log(`Recorded task ${quoted(task_id)} for agent ${quoted(request.agent_id)}`);

    callback(null, {
      accepted: true,
      reason: `Task ${task_id} recorded`
    });
  }

  requestPreemption(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    console.log(`Preemption requested for task ${quoted(request.task_id)} (agent ${quoted(request.agent_id)}): ${quoted(request.reason)}`);
    
    // For this simple implementation, we'll just acknowledge the preemption
    callback(null, { enqueued: true });
  }

  shutdownAgent(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    console.log(`Shutdown requested for agent ${quoted(request.agent_id)}`);
    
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
    console.debug(`Polling activity buffer for agent ${quoted(request.agent_id)}`);
    
    const entries = this.activityBuffer.get(request.agent_id) || [];
    callback(null, { entries });
  }

  purgeActivity(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    console.debug(`Purging activity for agent ${quoted(request.agent_id)}`);
    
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

if (isMain(import.meta.url)) {
  const scheduler = new SchedulerServiceImpl();
  const server = new grpc.Server();
  server.addService(loadService('scheduler.proto', SERVICE), {
    SubmitTask: scheduler.submitTask.bind(scheduler),
    RequestPreemption: scheduler.requestPreemption.bind(scheduler),
    ShutdownAgent: scheduler.shutdownAgent.bind(scheduler),
    PollActivityBuffer: scheduler.pollActivityBuffer.bind(scheduler),
    PurgeActivity: scheduler.purgeActivity.bind(scheduler),
  });
  addHealthService(server, [SERVICE]);
  runService({
    server, name: 'Scheduler', port: numberFromEnv('SCHEDULER_PORT', 50053, 0, 65535), portSetting: 'SCHEDULER_PORT',
    stop: () => {
      console.log('Final state:', scheduler.getStatus());
      controlStream?.stop();
    },
  });
  orchestrateControlFlow().catch(err => console.error('scheduler control loop error:', err));
}

// ---- CONTROL orchestration below ----

const DEMO_ROOT = fileURLToPath(new URL('../agents', import.meta.url));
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
  const register = () => registry.registerAgent({
    agent_id: agentId,
    name: 'Scheduler',
    description: 'CONTROL orchestrator',
    capabilities: ['scheduler'],
    communication_class: 'COMMUNICATION_CLASS_UNSPECIFIED',
    modalities_supported: [],
    reasoning_connectors: [],
  });
  const warn = (error: Error) => console.warn(`[scheduler] registry: ${error.message}`);
  // The registry forgets its agents when it restarts.
  const heartbeat = async () => {
    const ok = await registry.heartbeat(agentId, 'AGENT_STATE_UNSPECIFIED', { role: 'scheduler' });
    if (!ok) await register();
  };
  await register().catch(warn);
  setInterval(() => { heartbeat().catch(warn); }, 30_000);

  const sendCommand = async (to: string, command: unknown, correlationId: string) => {
    const { accepted, reason } = await router.sendMessage(buildEnvelope({
      producer_id: agentId, message_type: MessageType.CONTROL,
      content_type: 'application/vnd.sw4rm.scheduler.command+json;v=1',
      payload: Buffer.from(JSON.stringify(command), 'utf-8'), correlation_id: correlationId,
    }));
    if (!accepted) throw new Error(`command for ${to} not accepted: ${reason}`);
  };

  console.log('[scheduler] waiting for CONTROL...');
  const stream = createResilientIncomingStream(router, agentId);
  controlStream = stream;
  stream.on('data', async (item: any) => {
    try {
      const msg = item?.msg; if (!msg) return;
      // At once, because planning takes longer than the router waits.
      router.ackStreamItem(agentId, item).catch(e => console.warn('[scheduler] delivery not acknowledged:', e.message));
      if (String(msg.content_type) !== 'application/vnd.sw4rm.scheduler.command+json;v=1') return;
      const body = JSON.parse(Buffer.from(msg.payload || new Uint8Array()).toString('utf8'));
      const stage: string = body?.stage || '';
      const params: any = body?.params || body?.input || {};
      const corr: string = String(msg.correlation_id || '');
      const needsLlm = stage === 'prompt' || stage === 'plan' || (stage === 'run' && !params?.commands);
      if (needsLlm && !isLlmAllowed()) {
        console.warn(`[scheduler] ${stage} refused: set ${ALLOW_LLM_VARIABLE}=1 to let messages start LLM calls`);
        return;
      }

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
        if (backendPrompt) await sendCommand('backend', mk('backend', backendPrompt), corr);
        if (frontendPrompt) await sendCommand('frontend', mk('frontend', frontendPrompt), corr);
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
            'Execution cwd for agents is ./generated_app. Each command is python3 or node and a file, or npm start, npm test or npm run <script>; no shell compounds, no cd. ' +
            'Backend example: "python3 backend/server.py"; Frontend example: "python3 frontend/server.py".\n\n' +
            (guidance ? `Guidance: ${JSON.stringify(guidance)}` : '');
          const runObj = await runClaudeStreamJson(runPrompt);
          commands = runObj?.commands;
        }
        if (!commands) { console.warn('[scheduler] no commands derived for run'); return; }
        const errors = await dispatchRunCommands(commands, (to, command) => sendCommand(to, command, corr));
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
