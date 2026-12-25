#!/usr/bin/env tsx

// Reference registry. Agents stay registered until they deregister (spec 14).

import * as grpc from '@grpc/grpc-js';
import { addHealthService, isMain, loadService, numberFromEnv, quoted, runService } from './service.ts';

const SERVICE = 'sw4rm.registry.RegistryService';

interface AgentInfo {
  agent_id: string;
  name: string;
  description: string;
  capabilities: string[];
  communication_class: number;
  modalities_supported: string[];
  reasoning_connectors: string[];
  registered_at: number;
  last_heartbeat: number;
  state?: number;
  health: { [key: string]: string };
}

class RegistryServiceImpl {
  private agents = new Map<string, AgentInfo>();

  constructor() {
    console.log('Registry service initialized');
  }

  // gRPC service methods
  registerAgent(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    const agent = request.agent;
    
    if (!agent || !agent.agent_id) {
      callback({
        code: grpc.status.INVALID_ARGUMENT,
        details: 'Agent descriptor and agent_id required'
      });
      return;
    }

    const agentId = agent.agent_id;
    const currentTime = Date.now();

    if (this.agents.has(agentId)) {
      console.warn(`Agent ${quoted(agentId)} already registered, updating`);
    }

    const agentInfo: AgentInfo = {
      agent_id: agentId,
      name: agent.name || '',
      description: agent.description || '',
      capabilities: agent.capabilities || [],
      communication_class: agent.communication_class || 0,
      modalities_supported: agent.modalities_supported || [],
      reasoning_connectors: agent.reasoning_connectors || [],
      registered_at: currentTime,
      last_heartbeat: currentTime,
      health: {},
    };

    this.agents.set(agentId, agentInfo);
    console.log(`Registered agent: ${quoted(agentId)} (${quoted(agent.name || 'Unnamed')})`);

    callback(null, {
      accepted: true,
      reason: `Agent ${agentId} registered successfully`
    });
  }

  heartbeat(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    const agentId = request.agent_id;

    if (!this.agents.has(agentId)) {
      console.warn(`Heartbeat from unregistered agent: ${quoted(agentId)}`);
      callback(null, { ok: false });
      return;
    }

    const agentInfo = this.agents.get(agentId)!;
    agentInfo.last_heartbeat = Date.now();
    agentInfo.state = request.state;
    agentInfo.health = request.health || {};

    console.debug(`Heartbeat from ${quoted(agentId)}, state: ${request.state}`);
    callback(null, { ok: true });
  }

  deregisterAgent(call: grpc.ServerUnaryCall<any, any>, callback: grpc.sendUnaryData<any>): void {
    const request = call.request;
    const agentId = request.agent_id;

    if (this.agents.has(agentId)) {
      this.agents.delete(agentId);
      console.log(`Deregistered agent: ${quoted(agentId)}, reason: ${quoted(request.reason || 'No reason')}`);
      callback(null, { ok: true });
    } else {
      console.warn(`Attempted to deregister unknown agent: ${quoted(agentId)}`);
      callback(null, { ok: false });
    }
  }

  stop(): void {
    console.log(`Final state: ${this.agents.size} registered agents`);
    for (const agent of this.agents.values()) console.log(`  - ${quoted(agent.agent_id)}: ${quoted(agent.name)}`);
  }
}

if (isMain(import.meta.url)) {
  const registry = new RegistryServiceImpl();
  const server = new grpc.Server();
  server.addService(loadService('registry.proto', SERVICE), {
    RegisterAgent: registry.registerAgent.bind(registry),
    Heartbeat: registry.heartbeat.bind(registry),
    DeregisterAgent: registry.deregisterAgent.bind(registry),
  });
  addHealthService(server, [SERVICE]);
  runService({
    server, name: 'Registry', port: numberFromEnv('REGISTRY_PORT', 50052, 0, 65535), portSetting: 'REGISTRY_PORT',
    stop: () => registry.stop(),
  });
}
