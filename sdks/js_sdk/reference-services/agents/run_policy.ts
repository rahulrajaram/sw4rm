// Shared run-command policy for the reference agents (campaign R2).
//
// The run stage used to execute message-derived strings through a shell
// spawn with an unmediated fallback to the raw suggestion. This
// module replaces that with:
//   - an argv allowlist (no shell anywhere): an interpreter and a file of the
//     workspace, or one of the project's own npm scripts,
//   - strict validation of every argument,
//   - fail-closed behavior when LLM confirmation is unavailable or its output
//     is unusable (the raw suggestion is never executed),
//   - an operator opt-in in the agent's own environment. The `confirm` flag in
//     a message is not approval, because any producer can send one.
//
// Legacy single-string commands are accepted only when they survive a strict
// tokenizer plus the same allowlist — shell compounds like
// "cd backend && python3 server.py" are rejected, never re-interpreted.

import { closeSync, openSync, realpathSync, statSync } from 'node:fs';
import path from 'node:path';

export const ALLOWED_INTERPRETERS: ReadonlySet<string> = new Set([
  'python3',
  'python',
  'node',
  'npm',
]);

// Characters that make an argument shell- or path-hostile. The argv form is
// executed without a shell, so these are rejected defensively (and make
// legacy string parsing fail closed rather than approximate).
const FORBIDDEN = /[;&|`$<>(){}*"'\n\r\\]/;
const MAX_ARGV_LENGTH = 16;
const MAX_ARG_LENGTH = 512;

/** Set to `1` in an agent's environment to let it run commands. */
export const ALLOW_RUN_VARIABLE = 'SW4RM_DEMO_ALLOW_RUN';

/** Set to `1` in an agent's environment to let messages start LLM calls. */
export const ALLOW_LLM_VARIABLE = 'SW4RM_DEMO_ALLOW_LLM';

export function isLlmAllowed(): boolean {
  return process.env[ALLOW_LLM_VARIABLE] === '1';
}

/** The parts of an argument that a program may read as a path. */
function pathCandidates(arg: string): string[] {
  const candidates = arg.split('='); // --flag=value
  if (/^-[^-]/.test(arg)) candidates.push(arg.slice(2)); // -dvalue
  return candidates;
}

/**
 * npm may only run the project's own scripts: `exec` and `x` run any package,
 * and its options can name another project or shell. Options after `--` are for
 * the script.
 */
function isAllowedNpmCommand([command, ...rest]: string[]): boolean {
  if (command === 'run' && (rest[0] === undefined || rest.shift()!.startsWith('-'))) return false;
  return ['run', 'start', 'test'].includes(command) && (rest.length === 0 || rest[0] === '--');
}

export type RunArgv = { ok: true; argv: string[] };
export type RunRejection = { ok: false; error: string };
export type RunResolution = RunArgv | RunRejection;

export function validateRunArgv(argv: unknown): RunResolution {
  if (!Array.isArray(argv) || argv.length === 0) {
    return { ok: false, error: 'run command must be a non-empty argv array' };
  }
  if (argv.length > MAX_ARGV_LENGTH) {
    return { ok: false, error: `run command exceeds ${MAX_ARGV_LENGTH} arguments` };
  }
  for (const raw of argv) {
    if (typeof raw !== 'string' || raw.length === 0) {
      return { ok: false, error: 'run command arguments must be non-empty strings' };
    }
    if (raw.length > MAX_ARG_LENGTH) {
      return { ok: false, error: `run command argument too long: ${raw.slice(0, 32)}…` };
    }
    if (FORBIDDEN.test(raw)) {
      return { ok: false, error: `run command argument contains forbidden characters: ${JSON.stringify(raw)}` };
    }
    const paths = pathCandidates(raw);
    if (paths.some(part => part.startsWith('/'))) {
      return { ok: false, error: `absolute paths are not allowed in run commands: ${JSON.stringify(raw)}` };
    }
    if (paths.some(part => part.split('/').includes('..'))) {
      return { ok: false, error: `path traversal is not allowed in run commands: ${JSON.stringify(raw)}` };
    }
  }
  const interpreter = argv[0];
  if (!ALLOWED_INTERPRETERS.has(interpreter)) {
    return {
      ok: false,
      error: `interpreter ${JSON.stringify(interpreter)} is not in the allowlist (${[...ALLOWED_INTERPRETERS].join(', ')})`,
    };
  }
  if (interpreter === 'npm' && !isAllowedNpmCommand(argv.slice(1))) {
    return { ok: false, error: 'npm is allowed only as "npm start", "npm test" or "npm run <script>", with "--" before other arguments' };
  }
  // Options such as -c, -m or --require run code that is in no file here.
  if (interpreter !== 'npm' && (argv[1] === undefined || argv[1].startsWith('-'))) {
    return { ok: false, error: `${interpreter} must be followed by the file to run` };
  }
  return { ok: true, argv: argv as string[] };
}

/** Why the file that a valid command runs is not a file of the workspace, if so. */
function workspaceProblem(argv: string[], baseDir: string): string | undefined {
  // Without a package.json here, npm would use one of a parent directory.
  const file = argv[0] === 'npm' ? 'package.json' : argv[1];
  try {
    const base = realpathSync(baseDir);
    const real = realpathSync(path.join(base, file));
    if (!real.startsWith(base + path.sep)) return `${JSON.stringify(file)} leads outside the workspace`;
    return statSync(real).isFile() ? undefined : `${JSON.stringify(file)} is not a file`;
  } catch {
    return `${JSON.stringify(file)} is not in the workspace`;
  }
}

export function parseRunCommand(raw: string): RunResolution {
  const cmd = typeof raw === 'string' ? raw.trim() : '';
  if (!cmd) return { ok: false, error: 'run command is empty' };
  if (FORBIDDEN.test(cmd)) {
    return { ok: false, error: 'run command contains forbidden characters (shell compounds are rejected)' };
  }
  return validateRunArgv(cmd.split(/\s+/).filter(part => part.length > 0));
}

export function validateRunCmdString(raw: string): RunResolution {
  return parseRunCommand(raw);
}

const RUN_TARGETS = ['backend', 'frontend'] as const;

/**
 * Validate the scheduler's `commands` and send each agent its run command.
 * Nothing is sent unless every command is valid; the errors are returned.
 */
export async function dispatchRunCommands(
  commands: any,
  send: (to: string, command: unknown) => Promise<unknown>,
): Promise<Record<string, string>> {
  const resolved = RUN_TARGETS.map(to => ({ to, result: parseRunCommand(commands?.[to]?.run_cmd) }));
  const errors: Record<string, string> = {};
  for (const { to, result } of resolved) {
    if (!result.ok) errors[to] = result.error;
  }
  if (Object.keys(errors).length > 0) return errors;
  for (const { to, result } of resolved) {
    await send(to, {
      schema_version: 1, to, stage: 'run', params: { cmd_argv: (result as RunArgv).argv, confirm: true },
    });
  }
  return {};
}

export interface RunStageParams {
  cmd?: unknown;
  cmd_argv?: unknown;
  confirm?: unknown;
}

export interface RunStageDeps {
  /** LLM confirmation callback (mockable in tests). */
  runClaude: (prompt: string) => Promise<any>;
  /** Process spawner (mockable in tests); MUST NOT be given a shell option. */
  spawnFn: (
    program: string,
    args: string[],
    options: { cwd: string; stdio: ['ignore', number, number] },
  ) => { pid?: number; once(event: 'error', listener: (error: Error) => void): unknown };
  baseDir: string;
  /** The command's output is appended to this file. */
  logPath: string;
  writePid: (pid: string) => void;
}

export interface RunStageResult {
  status: 'ok' | 'error';
  info: Record<string, unknown>;
}

/**
 * Execute the confirmed run stage, or fail closed. Does nothing unless the
 * operator set {@link ALLOW_RUN_VARIABLE} for this process. Never spawns a
 * shell and never falls back to the raw suggestion when LLM confirmation is
 * missing.
 */
export async function executeRunStage(
  params: RunStageParams,
  deps: RunStageDeps,
): Promise<RunStageResult> {
  if (process.env[ALLOW_RUN_VARIABLE] !== '1') {
    return {
      status: 'error',
      info: { error: 'run_disabled', detail: `set ${ALLOW_RUN_VARIABLE}=1 in the agent's environment to run commands` },
    };
  }
  if (params.confirm !== true) {
    return { status: 'error', info: { error: 'run_not_confirmed' } };
  }

  let resolution: RunResolution;
  if (params.cmd_argv !== undefined) {
    resolution = validateRunArgv(params.cmd_argv);
    if (!resolution.ok) return { status: 'error', info: { error: resolution.error } };
  } else if (typeof params.cmd === 'string' && params.cmd.trim()) {
    // Confirm-then-run: the LLM reviews the suggestion and returns the argv.
    // Any failure is terminal — the raw suggestion is never executed.
    const suggested = params.cmd;
    if (!isLlmAllowed()) {
      return {
        status: 'error',
        info: { error: 'llm_disabled', detail: `set ${ALLOW_LLM_VARIABLE}=1 to let messages start LLM calls` },
      };
    }
    let resultObj: any;
    try {
      resultObj = await deps.runClaude(buildConfirmationPrompt(suggested));
    } catch {
      return { status: 'error', info: { error: 'llm_confirmation_unavailable', cmd: suggested } };
    }
    const runCmd = resultObj && typeof resultObj.run_cmd === 'string' ? resultObj.run_cmd : undefined;
    if (!runCmd) {
      return { status: 'error', info: { error: 'llm_confirmation_unavailable', cmd: suggested } };
    }
    resolution = validateRunCmdString(runCmd);
    if (!resolution.ok) return { status: 'error', info: { error: resolution.error, cmd: runCmd } };
  } else {
    return { status: 'error', info: { error: 'no_run_command' } };
  }

  const argv = (resolution as RunArgv).argv;
  const problem = workspaceProblem(argv, deps.baseDir);
  if (problem) return { status: 'error', info: { error: problem, argv } };
  try {
    const log = openSync(deps.logPath, 'a');
    let child: ReturnType<RunStageDeps['spawnFn']>;
    try {
      child = deps.spawnFn(argv[0], argv.slice(1), { cwd: deps.baseDir, stdio: ['ignore', log, log] });
    } finally {
      closeSync(log); // The command has its own copy.
    }
    if (child.pid === undefined) {
      const error = await new Promise<Error>(resolve => { child.once('error', resolve); });
      return { status: 'error', info: { error: error.message, argv } };
    }
    deps.writePid(String(child.pid));
    return { status: 'ok', info: { cmd: argv.join(' '), argv, pid: child.pid } };
  } catch (e: any) {
    return { status: 'error', info: { error: String(e?.message || e), argv } };
  }
}

export function buildConfirmationPrompt(suggested: string): string {
  return (
    'You are the run orchestrator. A suggested command was provided. ' +
    'Return JSON ONLY as {"run_cmd": string}. Execution cwd is ./generated_app. ' +
    'The command must be a single program with arguments (no shell compounds, no cd): ' +
    'python3 or node and a file, or npm start, npm test or npm run <script>. ' +
    `Suggested: ${JSON.stringify(suggested)}`
  );
}
