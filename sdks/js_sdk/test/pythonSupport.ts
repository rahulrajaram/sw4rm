import { spawnSync } from 'node:child_process';
import path from 'node:path';

/** Python interpreter that runs the reference servers for cross-SDK tests. */
export const python = process.env.SW4RM_TEST_PYTHON
  || (process.env.VIRTUAL_ENV ? path.join(process.env.VIRTUAL_ENV, 'bin/python') : 'python3');

/** False means the cross-SDK tests skip, which only a casual local run may do. */
export const hasPython = spawnSync(python, ['-c', 'import grpc'], { stdio: 'ignore' }).status === 0;

if (!hasPython && (process.env.CI || process.env.SW4RM_TEST_PYTHON)) {
  throw new Error(`${python} cannot import grpc, so the cross-SDK tests cannot run`);
}
