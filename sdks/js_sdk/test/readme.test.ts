// The README's samples compile as they are, and the ones that need services run against them.
import { spawn, type ChildProcess } from 'node:child_process';
import { once } from 'node:events';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest';
import { MessageType, RegistryClient, RouterClient, buildEnvelope } from '../src/index.js';

const root = fileURLToPath(new URL('..', import.meta.url));
const readme = fs.readFileSync(path.join(root, 'README.md'), 'utf8');
const manifest = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
const samples = [...readme.matchAll(/```(?:ts|typescript)\n([\s\S]*?)```/g)].map(([, code]) => code);
const SDK = "'@sw4rm/js-sdk'";

const children: ChildProcess[] = [];
let directory: string;
let registry: string;
let router: string;

function run(args: string[], env: Record<string, string> = {}) {
  const child = spawn(process.execPath, ['--import', 'tsx', ...args], { cwd: root, env: { ...process.env, ...env } });
  children.push(child);
  let output = '';
  for (const stream of [child.stdout, child.stderr]) stream.on('data', (chunk) => { output += chunk; });
  return { child, output: () => output };
}

async function start(source: string, setting: string): Promise<string> {
  const { output } = run([`reference-services/src/${source}.ts`], { [setting]: '0' });
  return vi.waitFor(() => {
    const found = /service started on (\S+)/.exec(output());
    if (!found) throw new Error(`not started: ${output()}`);
    return found[1];
  }, { timeout: 40_000, interval: 50 });
}

beforeAll(async () => {
  // Inside the package, so that its dependencies are found.
  directory = fs.mkdtempSync(path.join(root, 'node_modules', '.readme-'));
  [registry, router] = await Promise.all([
    start('registry-service-proper', 'REGISTRY_PORT'), start('router-service-proper', 'ROUTER_PORT')]);
}, 45_000);
afterAll(() => {
  for (const child of children) child.kill('SIGKILL');
  fs.rmSync(directory, { recursive: true, force: true });
});

describe('README', () => {
  it('has samples that compile', () => {
    const files = samples.map((code, index) => {
      const file = path.join(directory, `sample${index}.mts`);
      fs.writeFileSync(file, code);
      return file;
    });
    expect(files.length).toBeGreaterThan(8);
    const program = ts.createProgram(files, {
      strict: true, noEmit: true, skipLibCheck: true, target: ts.ScriptTarget.ES2022,
      module: ts.ModuleKind.NodeNext, moduleResolution: ts.ModuleResolutionKind.NodeNext,
      moduleDetection: ts.ModuleDetectionKind.Force, types: ['node'], typeRoots: [path.join(root, 'node_modules/@types')],
      paths: { '@sw4rm/js-sdk': [path.join(root, 'src/index.ts')] },
    });
    const problems = ts.getPreEmitDiagnostics(program).map((problem) =>
      `${problem.file && path.basename(problem.file.fileName)}: ${ts.flattenDiagnosticMessageText(problem.messageText, ' ')}`);
    expect(problems).toEqual([]);
  }, 60_000);

  it('receives messages that are not JSON', () => {
    // The function of the sample that reads the recipient, on its own.
    const [source] = /function recipient[\s\S]*?\n}\n/.exec(readme)!;
    const recipient = new Function(`${ts.transpile(source)}; return recipient;`)();
    expect(recipient(Buffer.from('{"to":"b"}'))).toBe('b');
    for (const payload of [undefined, Buffer.from('plain'), Buffer.from('null')]) expect(recipient(payload)).toBeUndefined();
  });

  it.each([
    ['registers an agent', 'registerAgent(', /true/],
    ['exchanges a message and its ACK', 'sendMessageWithAck(', /agent-b works on \S+\n(?:.*\n)*?FULFILLED/],
  ])('%s', async (_name, marker, expected) => {
    const code = samples.find((sample) => sample.includes(marker))!
      .replace(SDK, JSON.stringify(path.join(root, 'src/index.ts')))
      .replace('localhost:50052', registry).replace('localhost:50051', router);
    const file = path.join(directory, 'run.mts');
    fs.writeFileSync(file, code);
    const { child, output } = run([file]);
    const [status] = await once(child, 'close');
    expect(output()).toMatch(expected);
    expect(status).toBe(0);
  }, 60_000);

  it('links to the release that it ships with', () => {
    const versions = [...readme.matchAll(/npm-v([\w.]+)/g)].map(([, version]) => version);
    expect(new Set(versions)).toEqual(new Set([manifest.version]));
    // npm shows this page without the repository around it.
    expect(readme).not.toMatch(/\]\((?!https:|#)/);
    expect(fs.readFileSync(path.join(root, 'LICENSE'), 'utf8')).toContain('Apache License');
  });
});

describe.each(['echoAgent', 'advancedAgent'])('%s', (name) => {
  it('says what is missing when no service runs', async () => {
    const { child, output } = run([
      `examples/${name}.ts`, '--registry', '127.0.0.1:1', ...(name === 'advancedAgent' ? ['--data-dir', directory] : [])]);
    const [status] = await once(child, 'close');
    expect(status).toBe(1);
    expect(output()).toContain('reference-services/README.md');
  }, 60_000);

  it('answers a message once, and leaves those for others alone', async () => {
    const id = `${name}-1`;
    const probe = new RouterClient({ address: router });
    const agents = new RegistryClient({ address: registry });
    const answers: string[] = [];
    const acks: Promise<unknown>[] = [];
    const stream = probe.streamIncoming('probe').on('error', () => undefined);
    stream.on('data', (item) => {
      if (item.msg.producer_id === id) answers.push(item.msg.correlation_id);
      acks.push(probe.ackStreamItem('probe', item));
    });
    await once(stream, 'metadata');
    const send = (to: string, correlation_id: string) => probe.sendMessage(buildEnvelope({
      producer_id: 'probe', message_type: MessageType.DATA, content_type: 'application/json', correlation_id,
      payload: Buffer.from(JSON.stringify({ to })),
    }));
    const before = await send('nobody', 'early');
    const { child } = run([
      `examples/${name}.ts`, '--agent-id', id, '--registry', registry, '--router', router,
      ...(name === 'advancedAgent' ? ['--data-dir', directory] : [])]);
    // The router counts one recipient more once the agent's stream is open.
    await vi.waitFor(async () => expect((await send('nobody', 'other')).reason).not.toBe(before.reason),
      { timeout: 40_000, interval: 100 });
    await send(id, 'mine');
    await vi.waitFor(() => expect(answers).toContain('mine'), { timeout: 40_000 });
    expect(answers).toEqual(['mine']);
    child.kill('SIGTERM');
    expect((await once(child, 'close'))[0]).toBe(0);
    // It acknowledged both, so a new stream in its name gets nothing but the next message.
    const again = probe.streamIncoming(id).on('error', () => undefined);
    const got = once(again, 'data');
    await send('nobody', 'next');
    expect((await got)[0].msg.correlation_id).toBe('next');
    expect(answers).toEqual(['mine']); // Nor did it answer again later.
    again.cancel();
    stream.cancel();
    await Promise.all(acks);
  }, 60_000);
});
