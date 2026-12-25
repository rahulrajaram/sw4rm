// CommonJS callers need types that are CommonJS as well. The declarations are the same;
// the package.json beside them says how TypeScript has to read them.
import { cpSync, rmSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const dist = new URL('../dist/', import.meta.url);
const [types, cjsTypes] = ['types/', 'cjs-types/'].map((name) => fileURLToPath(new URL(name, dist)));
rmSync(cjsTypes, { recursive: true, force: true });
cpSync(types, cjsTypes, { recursive: true });
writeFileSync(`${cjsTypes}package.json`, '{ "type": "commonjs" }\n');
