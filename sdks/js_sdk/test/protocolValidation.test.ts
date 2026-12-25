// Copyright 2025 Rahul Rajaram
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import fs from 'node:fs';
import zlib from 'node:zlib';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { ProtocolClient } from '../src/clients/protocol.js';

// protobufjs >= 7.6.6 materializes map keys named __proto__ as real own
// properties on both encode and decode, so such keys now round-trip
// byte-exactly (D1).  Message FIELD names remain protected: protobufjs
// accesses them via m.<name>, which cannot address a property literally
// named __proto__.

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const probes = protoLoader.loadSync(
  path.join(root, 'tests/sdk_parity/wire_probe.proto'),
  { includeDirs: [path.join(root, 'protos')], keepCase: true, longs: String },
)['sw4rm.parity.WireProbe'] as unknown as grpc.ServiceDefinition;
const contract: { messages: Record<string, unknown[]> } = JSON.parse(
  zlib.gunzipSync(fs.readFileSync(path.join(root, 'tests/conformance_vectors/wire_vectors.json.gz'))).toString('utf8'));

describe('ProtocolClient prototype-reserved map keys', () => {
  const startWorkflow = '/sw4rm.workflow.WorkflowService/StartWorkflow' as const;
  let server: grpc.Server;
  let client: ProtocolClient;
  let received: any;

  beforeAll(async () => {
    const protos = path.join(root, 'protos');
    const service = protoLoader.loadSync(path.join(protos, 'workflow.proto'), {
      includeDirs: [protos], keepCase: true,
    })['sw4rm.workflow.WorkflowService'] as grpc.ServiceDefinition;
    server = new grpc.Server();
    server.addService(service, {
      StartWorkflow(call: any, done: any) {
        received = call.request;
        done(null, { success: true });
      },
    });
    const port = await new Promise<number>((resolve, reject) => {
      server.bindAsync('127.0.0.1:0', grpc.ServerCredentials.createInsecure(), (error, bound) =>
        error ? reject(error) : resolve(bound));
    });
    client = new ProtocolClient({ address: `127.0.0.1:${port}`, deadlineMs: 5000 });
  });
  afterAll(() => {
    client?.close();
    server?.forceShutdown();
  });

  // JSON.parse creates __proto__ as an own property; an object literal would
  // set the prototype instead.
  it.each([
    '{"__proto__":"polluted","normal":"kept"}',
    '{"normal":"value","constructor":"stored","toString":"stored","":"empty key"}',
  ])('sends the map %s to the server unchanged', async (metadata) => {
    await client.call(startWorkflow, { workflow_id: 'wf-1', metadata: JSON.parse(metadata) });
    expect(Object.entries(received.metadata).sort()).toEqual(Object.entries(JSON.parse(metadata)).sort());
  });

  it('round-trips an own __proto__ map key byte-exactly', () => {
    const request = JSON.parse(
      '{"workflow_id":"wf-1","metadata":{"__proto__":"polluted","normal":"kept"}}',
    );
    const type = 'sw4rm.workflow.StartWorkflowRequest';
    const index = Object.keys(contract.messages).indexOf(type);
    const probe = probes[`Message${index}`];
    const wire = probe.requestSerialize(request as grpc.protobuf.Message);
    const decoded = probe.requestDeserialize(wire) as Record<string, any>;
    expect(Buffer.from(probe.requestSerialize(decoded))).toEqual(Buffer.from(wire));
  });

  it('rejects a __proto__ message field name the same way', () => {
    const request = JSON.parse('{"workflow_id":"wf-1","__proto__":"x"}');
    expect(() => client.call(startWorkflow, request)).toThrow(TypeError);
    expect(() => client.call(startWorkflow, request)).toThrow(/__proto__/);
  });
});
