// Exercise the distributable layout without falling back to monorepo sources.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { cpSync, mkdtempSync, mkdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { hostname, tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = fileURLToPath(new URL('..', import.meta.url));
const isolated = mkdtempSync(path.join(tmpdir(), 'sw4rm-package-'));
try {
  const { files } = JSON.parse(readFileSync(path.join(root, 'package.json'), 'utf8'));
  for (const entry of ['package.json', ...files]) {
    cpSync(path.join(root, entry), path.join(isolated, entry), { recursive: true });
  }
  // Reuse declared, already-installed dependencies; no package installation.
  symlinkSync(path.join(root, 'node_modules'), path.join(isolated, 'node_modules'), 'dir');
  const manifest = JSON.parse(readFileSync(path.join(isolated, 'package.json'), 'utf8'));
  const require = createRequire(path.join(isolated, 'package.json'));
  const esm = await import(pathToFileURL(path.join(isolated, manifest.exports['.'].import.default)).href);
  const cjs = require(path.join(isolated, manifest.exports['.'].require.default));
  for (const [format, sdk] of [['ESM', esm], ['CommonJS', cjs]]) {
    assert.equal(sdk.version, manifest.version);
    // Test runners supply `require` to ES modules; only plain Node shows a lapse.
    const { hlc_timestamp } = sdk.buildEnvelope({ producer_id: 'a', message_type: 2 });
    assert.equal(hlc_timestamp.split(':0:')[1], hostname() || 'unknown');
    const router = new sdk.RouterClient({ address: '127.0.0.1:1' });
    assert.equal(typeof router.ackDelivery, 'function');
    // Construction loads every packaged schema. Inspect the actual RPC binding.
    assert.equal(typeof router.client.AckDelivery, 'function');
    router.client.close();
    const protocol = new sdk.ProtocolClient({ address: '127.0.0.1:1' });
    for (const [rpc, definition] of Object.entries(sdk.protocolMethods)) {
      const { client, method } = protocol.resolve(rpc, definition.serverStreaming);
      assert.equal(typeof client[method], 'function', rpc);
    }
    protocol.close();
    console.log(`${format} package import, ACK and ${Object.keys(sdk.protocolMethods).length} RPC bindings passed`);
  }

  // A TypeScript project of either format must find the types under the package's name.
  const consumer = path.join(isolated, 'consumer');
  mkdirSync(path.join(consumer, 'node_modules', '@sw4rm'), { recursive: true });
  symlinkSync(isolated, path.join(consumer, 'node_modules', '@sw4rm', 'js-sdk'), 'dir');
  const program = "import { RouterClient } from '@sw4rm/js-sdk';\nnew RouterClient({ address: 'localhost:1' });\n";
  for (const name of ['app.cts', 'app.mts']) writeFileSync(path.join(consumer, name), program);
  execFileSync(process.execPath, [
    path.join(root, 'node_modules/typescript/bin/tsc'), '--noEmit', '--strict', '--target', 'es2022',
    '--module', 'node16', '--typeRoots', path.join(root, 'node_modules/@types'), '--types', 'node', 'app.cts', 'app.mts',
  ], { cwd: consumer, stdio: 'inherit' });
  console.log('Types resolve from CommonJS and ES modules');
} finally {
  rmSync(isolated, { recursive: true, force: true });
}
