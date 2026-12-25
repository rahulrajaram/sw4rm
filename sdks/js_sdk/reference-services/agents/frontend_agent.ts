#!/usr/bin/env tsx
// moved to agents/

// Frontend agent for the client_server_llm demo (JS)
// Registers as "frontend", listens for CONTROL scheduler commands (generate/run),
// invokes `claude` CLI, writes files under ./generated_app/frontend, and serves frontend on run.

import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import fs from 'node:fs';

import {
  RegistryClient,
  RouterClient,
  buildEnvelope,
  createResilientIncomingStream,
  MessageType,
} from '../../../../sdks/js_sdk/src/index.ts';
import { createClaudeRunner } from './claude_cli.ts';
import { ALLOW_LLM_VARIABLE, executeRunStage, isLlmAllowed } from './run_policy.ts';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const ROOT = __dirname; // examples/reference-services/js/client_server_llm
const GEN_ROOT = path.join(ROOT, 'generated_app', 'frontend');
const SESSION_FILE = path.join(ROOT, '.frontend_session_id');

// --- logging helpers ---
const COLOR_RESET = '\u001b[0m';
const COLOR = '\u001b[35m'; // magenta for frontend
const GREEN = '\u001b[32m';
const RED = '\u001b[31m';
function supportsColor(): boolean {
  try { return process.stdout.isTTY && !process.env.NO_COLOR; } catch { return false; }
}
function tag(): string { return supportsColor() ? `${COLOR}[frontend]${COLOR_RESET}` : '[frontend]'; }
function log(msg: string) { console.log(`${tag()} ${msg}`); }
function logSuccess(msg: string) { console.log(supportsColor() ? `${tag()} ${GREEN}${msg}${COLOR_RESET}` : `${tag()} ${msg}`); }
function logError(msg: string) { console.error(supportsColor() ? `${tag()} ${RED}${msg}${COLOR_RESET}` : `${tag()} ${msg}`); }

function ensureWorkspace() {
  fs.mkdirSync(path.join(ROOT, 'generated_app'), { recursive: true });
  fs.mkdirSync(GEN_ROOT, { recursive: true });
}

const runClaude = createClaudeRunner({ sessionFile: SESSION_FILE, log, logError });

/** Write the program that serves the page: a run command must name a file. */
function writeServer(): string {
  fs.writeFileSync(path.join(GEN_ROOT, 'server.py'), `import functools
import http.server
import os

handler = functools.partial(
    http.server.SimpleHTTPRequestHandler, directory=os.path.dirname(os.path.abspath(__file__))
)
http.server.ThreadingHTTPServer(('127.0.0.1', 5173), handler).serve_forever()
`, 'utf8');
  return 'server.py';
}

function writeFrontendFiles(resultObj: any, fallbackPrompt: string): string[] {
  fs.mkdirSync(GEN_ROOT, { recursive: true });
  const files = (resultObj && Array.isArray(resultObj.files)) ? resultObj.files : undefined;
  const written: string[] = [];
  if (files) {
    for (const f of files) {
      try {
        const relRaw = String(f?.path ?? 'unknown.txt');
        const norm = relRaw.replaceAll('\\\\', '/').replace(/^\/+/, '');
        let parts = norm.split('/').filter(p => p && p !== '.' && p !== '..');
        if (parts[0] === 'generated_app') parts = parts.slice(1);
        if (parts[0] === 'frontend') parts = parts.slice(1);
        if (parts.length === 0) parts = ['unknown.txt'];
        const outPath = path.join(GEN_ROOT, ...parts);
        fs.mkdirSync(path.dirname(outPath), { recursive: true });
        const encoding = String(f?.encoding || '').toLowerCase();
        if (f?.content_b64 || encoding === 'base64') {
          const b64 = String(f?.content_b64 || f?.content || '');
          const buf = Buffer.from(b64, 'base64');
          fs.writeFileSync(outPath, buf);
        } else {
          const text = typeof f?.content === 'string' ? f.content : '';
          fs.writeFileSync(outPath, text, 'utf8');
        }
        if (f?.executable === true) {
          try { fs.chmodSync(outPath, 0o755); } catch {}
        }
        written.push(path.relative(GEN_ROOT, outPath));
      } catch {}
    }
    if (!written.includes('server.py')) written.push(writeServer());
    return written;
  }
  // Minimal fallback app (Python-parity)
  const indexHtml = `<!doctype html>
<html><head><meta charset="utf-8"><title>Frontend</title></head>
<body>
  <h1>Frontend</h1>
  <button id="btn">Call Backend</button>
  <pre id="out"></pre>
  <script src="index.js"></script>
</body></html>`;
  const indexJs = `const qs = new URLSearchParams(location.search);
const backend = qs.get('backend_url') || 'http://localhost:8000';
document.getElementById('btn').addEventListener('click', async () => {
  const url = backend.replace(/\/$/, '') + '/hello';
  try {
    const res = await fetch(url);
    document.getElementById('out').textContent = await res.text();
  } catch (e) {
    document.getElementById('out').textContent = String(e);
  }
});`;
  fs.writeFileSync(path.join(GEN_ROOT, 'index.html'), indexHtml, 'utf8');
  fs.writeFileSync(path.join(GEN_ROOT, 'index.js'), indexJs, 'utf8');
  fs.writeFileSync(path.join(GEN_ROOT, 'PROMPT.txt'), fallbackPrompt ?? '', 'utf8');
  return ['index.html', 'index.js', 'PROMPT.txt', writeServer()];
}

async function main() {
  ensureWorkspace();

  const ROUTER_HOST = process.env.ROUTER_HOST || 'localhost';
  const ROUTER_PORT = Number(process.env.ROUTER_PORT || '50051');
  const REGISTRY_HOST = process.env.REGISTRY_HOST || 'localhost';
  const REGISTRY_PORT = Number(process.env.REGISTRY_PORT || '50052');

  const router = new RouterClient({ address: `${ROUTER_HOST}:${ROUTER_PORT}` });
  const registry = new RegistryClient({ address: `${REGISTRY_HOST}:${REGISTRY_PORT}` });

  const agentId = 'frontend';
  try {
    await registry.registerAgent({
      agent_id: agentId,
      name: 'Frontend Agent',
      description: 'Generates frontend client',
      capabilities: ['frontend'],
      communication_class: 'COMMUNICATION_CLASS_UNSPECIFIED',
      modalities_supported: [],
      reasoning_connectors: [],
    });
  } catch {}

  // Heartbeats
  setInterval(() => {
    registry.heartbeat(agentId, 'AGENT_STATE_UNSPECIFIED', { role: 'frontend' }).catch(() => {});
  }, 30_000);

  const sendReport = async (report: object, correlationId: string) => {
    const env = buildEnvelope({
      producer_id: agentId,
      message_type: MessageType.NOTIFICATION,
      content_type: 'application/vnd.sw4rm.agent.report+json;v=1',
      payload: Buffer.from(JSON.stringify(report), 'utf8'),
      correlation_id: correlationId,
    });
    await router.sendMessage(env).catch(error => logError(`report not sent: ${error.message}`));
  };

  log('waiting for commands…');
  const processed = new Set<string>();
  const stream = createResilientIncomingStream(router, agentId);
  stream.on('data', async (item: any) => {
    const msg = item?.msg;
    if (!msg) return;
    // At once, because generating files takes longer than the router waits.
    router.ackStreamItem(agentId, item).catch(error => logError(`delivery not acknowledged: ${error.message}`));
    const ct = String(msg.content_type || '');
    if (ct !== 'application/vnd.sw4rm.scheduler.command+json;v=1') return;
    let cmd: any = {};
    try { cmd = JSON.parse(Buffer.from(msg.payload || new Uint8Array()).toString('utf8')); } catch {}
    const to = cmd?.to;
    if (to !== agentId) { log(`command rejected: missing or mismatched target '${to ?? ''}'`); return; }
    const stage = cmd?.stage;
    const params = cmd?.params || cmd?.input || {};
    const corr = String(msg.correlation_id || '');
    const key = JSON.stringify([corr, stage, params]);
    if (processed.has(key)) { log(`duplicate command ignored ${key}`); return; }
    processed.add(key);

    if (stage === 'generate') {
      const prompt = String(params?.prompt || '');
      if (!isLlmAllowed()) {
        logError(`generate refused: set ${ALLOW_LLM_VARIABLE}=1 to let messages start LLM calls`);
        await sendReport({ schema_version: 1, stage: 'generate', status: 'error', info: { error: 'llm_disabled' } }, corr);
        return;
      }
      log('generate: invoking claude…');
      const resultObj = await runClaude(prompt);
      let filesWritten: string[];
      try {
        filesWritten = writeFrontendFiles(resultObj, prompt);
      } catch (error) {
        const problem = `files not written: ${(error as Error).message}`;
        logError(problem);
        await sendReport({ schema_version: 1, stage: 'generate', status: 'error', info: { error: problem } }, corr);
        return;
      }
      const report = { schema_version: 1, stage: 'generate', status: 'ok', files: filesWritten };
      await sendReport(report, corr);
      const preview = filesWritten.slice(0, 5).join(', ') + (filesWritten.length > 5 ? '…' : '');
      logSuccess(`completed generate: status=ok files=${filesWritten.length} [${preview}]`);
    } else if (stage === 'run') {
      // Runs only if the operator allowed it in this agent's environment.
      const baseDir = path.join(ROOT, 'generated_app');
      const logPath = path.join(GEN_ROOT, 'service.log');
      const result = await executeRunStage(params, {
        runClaude,
        spawnFn: (program, args, options) => spawn(program, args, options),
        baseDir,
        logPath,
        writePid: (pid) => fs.writeFileSync(path.join(GEN_ROOT, '.service.pid'), pid, 'utf8'),
      });
      const status = result.status;
      const info = result.info;
      const report = { schema_version: 1, stage: 'run', status, info };
      await sendReport(report, corr);
      if (status === 'ok') logSuccess(`completed run: started pid=${info.pid} cmd='${info.cmd}'`);
      else logError(`completed run: failed error='${info.error || ''}'`);
    }
  });
  stream.on('reconnecting', (_nextDelay, err) => {
    logError(`stream ended (${err?.message ?? 'closed by the router'}); reconnecting`);
  });
}

main().catch(err => { logError(String(err?.stack || err)); process.exit(1); });
