import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile, exec, spawn } from 'node:child_process';
import { promisify } from 'node:util';
import { AsyncLocalStorage } from 'node:async_hooks';
import { randomUUID } from 'node:crypto';
import os from 'node:os';
import { monitorRhinoRun, RhinoRunError, type RunMonitorOptions } from './run-monitor.js';
const execFileAsync = promisify(execFile);
const execAsync = promisify(exec);

// ES module equivalent of __dirname
const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

export interface RhinoTarget {
  pipeId: string;
  processId: number;
  processVersion?: string;
}

interface RhinoSession {
  cli: string;
  id: string;
  target?: RhinoTarget;
  uncertain: boolean;
}

const sessions = new AsyncLocalStorage<RhinoSession>();
let sessionQueue: Promise<void> = Promise.resolve();

function controlDir(): string {
  return process.env.RHINO_CONTROL_DIR || path.join(os.homedir(), 'SplintFactoryFiles', 'control');
}

/** Only manager-launched instances, or an explicitly adopted instance, may be terminated. */
export function canManageRhinoTarget(target: RhinoTarget): boolean {
  if (process.env.RHINO_ALLOW_ATTACHED_RESTART === 'true') return true;
  try {
    const recorded = JSON.parse(fs.readFileSync(path.join(controlDir(), 'managed-rhino.json'), 'utf8'));
    return recorded.pipeId === target.pipeId && recorded.processId === target.processId;
  } catch { return false; }
}

function recordManagedTarget(target: RhinoTarget): void {
  fs.mkdirSync(controlDir(), { recursive: true });
  fs.writeFileSync(path.join(controlDir(), 'managed-rhino.json'), JSON.stringify(target));
}

/** Decode instance discovery without guessing at a default Rhino process. */
export function parseRhinoTargets(stdout: string): RhinoTarget[] {
  const raw = stdout.trim();
  const start = raw.indexOf('[');
  const end = raw.lastIndexOf(']');
  const parsed: unknown = JSON.parse(start >= 0 && end >= start ? raw.slice(start, end + 1) : raw);
  if (!Array.isArray(parsed)) throw new Error('RhinoCode instance discovery did not return an array');
  return parsed.map(target => {
    if (!target || typeof target.pipeId !== 'string' || !target.pipeId.trim() ||
        !Number.isSafeInteger(target.processId) || target.processId <= 0) {
      throw new Error('RhinoCode returned an invalid pipe ID or process ID');
    }
    return { pipeId: target.pipeId, processId: target.processId, processVersion: target.processVersion };
  });
}

/** Require an explicit selection when multiple instances are available. */
export function selectRhinoTarget(targets: RhinoTarget[], requested = process.env.RHINO_INSTANCE_ID): RhinoTarget | undefined {
  if (requested) {
    const target = targets.find(candidate => candidate.pipeId === requested);
    if (!target) throw new Error(`Configured Rhino instance is not available: ${requested}`);
    return target;
  }
  if (targets.length > 1) throw new Error('Multiple Rhino instances found; set RHINO_INSTANCE_ID explicitly');
  return targets[0];
}

/** Serialize callers in this process and exclude other processor/dev processes. */
export async function withRhinoSession<Result>(
  cli: string,
  operation: () => Promise<Result>,
  logger?: PinoLogger,
): Promise<Result> {
  const current = sessions.getStore();
  if (current) {
    if (current.cli !== cli) throw new Error('A Rhino session cannot switch CLI executables');
    return operation();
  }
  const previous = sessionQueue;
  let release!: () => void;
  sessionQueue = new Promise<void>(resolve => { release = resolve; });
  await previous;
  const lockPath = path.join(controlDir(), 'rhino-session.lock');
  let acquired = false;
  const session: RhinoSession = { cli, id: randomUUID(), uncertain: false };
  try {
    fs.mkdirSync(controlDir(), { recursive: true });
    let descriptor: number;
    try {
      descriptor = fs.openSync(lockPath, 'wx');
    } catch (error: any) {
      if (error?.code === 'EEXIST') {
        throw new Error(`Rhino is locked by another run or an unconfirmed previous run: ${lockPath}. Inspect the lock and stop that Rhino run before removing it.`);
      }
      throw error;
    }
    acquired = true;
    try {
      fs.writeFileSync(descriptor, JSON.stringify({ id: session.id, pid: process.pid, startedAt: new Date().toISOString() }));
    } finally { fs.closeSync(descriptor); }
    logger?.info({ sessionId: session.id }, 'Rhino session acquired');
    return await sessions.run(session, operation);
  } finally {
    try {
      if (acquired && session.uncertain) {
        fs.writeFileSync(lockPath, JSON.stringify({
          id: session.id, pid: process.pid, target: session.target, status: 'completion-unconfirmed',
        }));
        logger?.warn({ lockPath, target: session.target }, 'Rhino completion unconfirmed; retaining safety lock');
      } else if (acquired) {
        fs.unlinkSync(lockPath);
      }
    } finally { release(); }
  }
}

/** Prevent a timed-out Rhino run from receiving another job before recovery. */
export function markRhinoRunUncertain(): void {
  const session = sessions.getStore();
  if (session) session.uncertain = true;
}

/** Distinguish an unfinished dispatch from validation failures that never reached Rhino. */
export function isRhinoRunUncertain(): boolean {
  return sessions.getStore()?.uncertain ?? false;
}

async function discoverRhinoTarget(cli: string, logger?: PinoLogger): Promise<RhinoTarget | undefined> {
  const { stdout } = await executeRhinoCodeCli(cli, ['list', '--json'], { timeout: 8000 }, logger);
  return selectRhinoTarget(parseRhinoTargets(stdout));
}

async function sessionTarget(cli: string, logger?: PinoLogger): Promise<RhinoTarget> {
  const session = sessions.getStore();
  const target = session?.target ?? await discoverRhinoTarget(cli, logger);
  if (!target) throw new Error('No targetable Rhino instance found');
  if (session) session.target = target;
  return target;
}

// ===========================
// Rhino/RhinoCode Utilities
// ===========================

/**
 * Execute rhinocode CLI with any subcommand.
 * Works cross-platform (macOS/Windows).
 *
 * @param rhinoCodeCli - Path to rhinocode binary
 * @param args - Arguments to pass to rhinocode (e.g., ['pid'], ['command', 'script'], ['list', '--json'])
 * @param options - Optional execution options (timeout, env, etc.)
 * @param logger - Optional logger for diagnostics
 * @returns Promise resolving to stdout/stderr
 */
export async function executeRhinoCodeCli(
  rhinoCodeCli: string,
  args: string[],
  options: { timeout?: number; env?: NodeJS.ProcessEnv; signal?: AbortSignal } = {},
  logger?: { info: (obj: any, msg?: string) => void; warn: (obj: any, msg?: string) => void }
): Promise<{ stdout: string; stderr: string }> {
  if (args[0] !== 'list' && !sessions.getStore()) {
    return withRhinoSession(rhinoCodeCli, () => executeRhinoCodeCli(rhinoCodeCli, args, options, logger), logger);
  }
  try {
    const { timeout = 30_000, env, signal } = options;
    const target = args[0] === 'list' ? undefined : await sessionTarget(rhinoCodeCli, logger);
    const targetedArgs = target ? ['--rhino', target.pipeId, ...args] : args;
    logger?.info({ rhinoCodeCli, args: targetedArgs, timeout }, 'Executing rhinocode CLI');
    const { stdout, stderr } = await execFileAsync(rhinoCodeCli, targetedArgs, { timeout, env, signal });
    logger?.info({ stdout: stdout?.substring(0, 500), stderr: stderr?.substring(0, 500) }, 'rhinocode CLI command sent');
    return { stdout, stderr };
  } catch (err: any) {
    if (err?.killed && !options.signal?.aborted) markRhinoRunUncertain();
    logger?.warn({ error: err?.message, stdout: err?.stdout, stderr: err?.stderr }, 'rhinocode CLI failed');
    throw new Error(`rhinocode CLI failed: ${err?.message}`);
  }
}

/** Hold the session until Rhino, not merely its dispatch CLI, confirms completion. */
export async function runRhinoOperation(
  cli: string,
  args: string[],
  monitor: RunMonitorOptions,
  options: { timeout?: number; env?: NodeJS.ProcessEnv } = {},
  logger?: PinoLogger,
): Promise<{ stdout: string; stderr: string }> {
  for (const timeout of [monitor.maxTimeoutMs, monitor.noProgressTimeoutMs, monitor.inactivityTimeoutMs, monitor.pollMs ?? 150]) {
    if (!Number.isFinite(timeout) || timeout <= 0) throw new Error('Rhino timeouts must be positive finite numbers');
  }
  return withRhinoSession(cli, async () => {
    const controller = new AbortController();
    const watched = monitorRhinoRun({ ...monitor, signal: controller.signal });
    const dispatched = executeRhinoCodeCli(cli, args, { ...options, signal: controller.signal }, logger);
    try {
      const [result] = await Promise.all([dispatched, watched]);
      return result;
    } catch (error) {
      if (!(error instanceof RhinoRunError && error.reason === 'failure')) markRhinoRunUncertain();
      throw error;
    } finally {
      controller.abort();
      await Promise.allSettled([dispatched, watched]);
    }
  }, logger);
}

/** Execute a Python script with private, correlated logs in the existing Rhino interpreter. */
export async function runRhinoScript(
  cli: string,
  scriptPath: string,
  directory: string,
  options: { timeoutMs?: number; onLog?: (text: string) => void; args?: string[] } = {},
  logger?: PinoLogger,
): Promise<string> {
  return withRhinoSession(cli, async () => {
    const script = path.resolve(scriptPath);
    if (!fs.statSync(script).isFile()) throw new Error(`Rhino script does not exist: ${script}`);
    fs.mkdirSync(directory, { recursive: true });
    const runId = randomUUID();
    const runDir = fs.mkdtempSync(path.join(directory, 'run-'));
    const logPath = path.join(runDir, 'rhino.log');
    const wrapperPath = path.join(runDir, 'dispatch.py');
    const bridge = path.resolve(__dirname, '../../generators/src/rhino_run.py');
    const context = {
      run_id: runId, script, log_path: logPath, args: options.args ?? [],
      inbox_dir: path.join(runDir, 'inbox'), outbox_dir: path.join(runDir, 'outbox'),
    };
    fs.writeFileSync(wrapperPath,
      `import json, runpy\nrunpy.run_path(${JSON.stringify(bridge)}, init_globals={"RUN_CONTEXT": json.loads(${JSON.stringify(JSON.stringify(context))})})\n`, 'utf8');
    logger?.info({ runId, script, logPath }, 'Starting isolated Rhino script');
    await runRhinoOperation(cli, ['script', wrapperPath], {
      logPath,
      successMarker: `[RHINO_RUN:${runId}:SUCCESS]`,
      failureMarker: `[RHINO_RUN:${runId}:FAILURE]`,
      maxTimeoutMs: options.timeoutMs ?? 180_000,
      noProgressTimeoutMs: Math.min(options.timeoutMs ?? 180_000, 30_000),
      inactivityTimeoutMs: options.timeoutMs ?? 180_000,
      onLog: options.onLog,
    }, {}, logger);
    return logPath;
  }, logger);
}

/**
 * Execute a Rhino command via rhinocode CLI.
 * Convenience wrapper around executeRhinoCodeCli for 'command' subcommand.
 *
 * @param rhinoCodeCli - Path to rhinocode binary
 * @param commandString - Full Rhino command string (e.g., "! -_Grasshopper _Document _Open /path/to/file.gh _EnterEnd")
 * @param options - Optional execution options (timeout, env, etc.)
 * @param logger - Optional logger for diagnostics
 * @returns Promise resolving to stdout/stderr
 */
export async function executeRhinoCommand(
  rhinoCodeCli: string,
  commandString: string,
  options: { timeout?: number; env?: NodeJS.ProcessEnv } = {},
  logger?: { info: (obj: any, msg?: string) => void; warn: (obj: any, msg?: string) => void }
): Promise<{ stdout: string; stderr: string }> {
  return executeRhinoCodeCli(rhinoCodeCli, ['command', commandString], options, logger);
}

type PinoLogger = { info: (obj: any, msg?: string) => void; warn: (obj: any, msg?: string) => void };

function resolveRhinoHealthProbeScriptPath(): string {
  const candidates = [
    path.resolve(process.cwd(), 'generators/src/rhino_health_probe.py'),
    path.resolve(__dirname, '../../generators/src/rhino_health_probe.py')
  ];

  for (const candidate of candidates) {
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }

  return candidates[0];
}

function isRhinoExecutionProbeEnabled(): boolean {
  return (process.env.RHINO_EXECUTION_PROBE_ENABLED ?? 'true').toLowerCase() !== 'false';
}

function getRhinoExecutionProbeWaitMs(): number {
  const raw = Number(process.env.RHINO_EXECUTION_PROBE_WAIT_MS ?? 5000);
  if (!Number.isFinite(raw) || raw < 1000) {
    return 5000;
  }
  return Math.floor(raw);
}

function getRhinoStartupProbeGraceMs(): number {
  const raw = Number(process.env.RHINO_STARTUP_PROBE_GRACE_MS ?? 3000);
  if (!Number.isFinite(raw) || raw < 0) {
    return 3000;
  }
  return Math.floor(raw);
}

function getRhinoStartupFailFastUnhealthyAttempts(): number {
  const raw = Number(process.env.RHINO_STARTUP_FAIL_FAST_UNHEALTHY_ATTEMPTS ?? 0);
  if (!Number.isFinite(raw) || raw < 0) {
    return 0;
  }
  return Math.floor(raw);
}

function shouldStartScriptServerOnRhinoLaunch(): boolean {
  return (process.env.RHINO_START_SCRIPT_SERVER_ON_LAUNCH ?? 'true').toLowerCase() !== 'false';
}

function getRhinoStartupMacro(): string {
  const configured = (process.env.RHINO_STARTUP_COMMAND ?? 'StartScriptServer').trim();
  return configured.length > 0 ? configured : 'StartScriptServer';
}

// Check if Rhino process exists at OS level (independent of rhinocode)
async function rhinoProcessExists(target?: RhinoTarget): Promise<boolean> {
  try {
    if (target) {
      if (process.platform === 'win32') {
        const { stdout } = await execFileAsync('tasklist', ['/FI', `PID eq ${target.processId}`, '/NH'], { timeout: 5000 });
        return /Rhino\.exe/i.test(stdout);
      }
      const { stdout } = await execFileAsync('ps', ['-p', String(target.processId), '-o', 'comm='], { timeout: 5000 });
      return /(?:Rhino|Rhinoceros)$/i.test(stdout.trim());
    }
    if (process.platform === 'win32') {
      const { stdout } = await execAsync('tasklist /FI "IMAGENAME eq Rhino.exe" /NH', { timeout: 5000 });
      return stdout.includes('Rhino.exe');
    } else {
      const { stdout } = await execAsync('pgrep -i rhino', { timeout: 5000 });
      return stdout.trim().length > 0;
    }
  } catch {
    return false;
  }
}

async function waitForRhinoExit(target: RhinoTarget, timeoutMs = 15_000, pollMs = 500): Promise<boolean> {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    const stillRunning = await rhinoProcessExists(target);
    if (!stillRunning) {
      return true;
    }
    await new Promise(resolve => setTimeout(resolve, pollMs));
  }
  return !(await rhinoProcessExists(target));
}

// Query how many targetable Rhino instances rhinocode can see.
async function getRhinoTargetCount(
  rhinoCodeCli: string,
  logger?: PinoLogger
): Promise<number> {
  const target = await discoverRhinoTarget(rhinoCodeCli, logger);
  const session = sessions.getStore();
  if (session) session.target = target;
  return target ? 1 : 0;
}

async function checkRhinoExecutionProbe(
  rhinoCodeCli: string,
  startupExtraWaitMs: number,
  logger?: PinoLogger
): Promise<boolean> {
  const probeScriptPath = resolveRhinoHealthProbeScriptPath();
  if (!fs.existsSync(probeScriptPath)) {
    logger?.warn({ probeScriptPath }, 'Rhino execution probe script not found');
    return false;
  }

  try {
    const logPath = await runRhinoScript(rhinoCodeCli, probeScriptPath, path.join(controlDir(), 'rhino-probes'), {
      timeoutMs: getRhinoExecutionProbeWaitMs() + startupExtraWaitMs,
    }, logger);
    fs.rmSync(path.dirname(logPath), { recursive: true, force: true });
    logger?.info({}, 'Rhino execution probe passed');
    return true;
  } catch (err: any) {
    logger?.warn({ error: err?.message }, 'Rhino execution probe failed; private probe log retained');
    return false;
  }
}

// Windows-only check for GUI hung state ("Not Responding")
async function rhinoProcessResponding(logger?: PinoLogger): Promise<boolean> {
  if (process.platform !== 'win32') {
    return true;
  }

  try {
    const target = sessions.getStore()?.target;
    const script = [
      target ? `$proc = Get-Process -Id ${target.processId} -ErrorAction SilentlyContinue` : '$proc = $null',
      'if ($null -eq $proc) { Write-Output MISSING; exit 0 }',
      'if ($proc.Responding -eq $true) { Write-Output RESPONDING; exit 0 }',
      'if ($proc.Responding -eq $false) { Write-Output NOT_RESPONDING; exit 0 }',
      'Write-Output UNKNOWN; exit 0'
    ].join('; ');
    const { stdout } = await execFileAsync('powershell.exe', ['-NoProfile', '-Command', script], { timeout: 5000 });
    const state = ((stdout || '').trim().split(/\r?\n/).map(s => s.trim()).filter(Boolean).pop() || 'UNKNOWN');

    if (state === 'RESPONDING') {
      return true;
    }

    if (state === 'NOT_RESPONDING') {
      logger?.warn({}, 'Rhino process is present but Windows reports it is not responding');
      return false;
    }

    // Treat unknown states as non-blocking so transient PowerShell probe issues
    // do not force unnecessary Rhino restarts.
    logger?.info({ state }, 'Rhino process response state is non-blocking');
    return true;
  } catch (err: any) {
    logger?.warn(
      { error: err?.message },
      'Failed to read Rhino responding state from Windows; treating as non-blocking'
    );
    return true;
  }
}

/** Recover only the selected, managed process; never terminate unrelated Rhino sessions. */
export async function killRhinoProcess(rhinoCodeCli: string, logger?: PinoLogger): Promise<void> {
  if (!sessions.getStore()) return withRhinoSession(rhinoCodeCli, () => killRhinoProcess(rhinoCodeCli, logger), logger);
  let target = sessions.getStore()?.target ?? await discoverRhinoTarget(rhinoCodeCli, logger);
  if (!target) {
    try { target = JSON.parse(fs.readFileSync(path.join(controlDir(), 'managed-rhino.json'), 'utf8')); }
    catch { /* No recorded manager-owned process. */ }
  }
  if (!target) throw new Error('Cannot recover Rhino: no selected or recorded managed instance');
  if (!canManageRhinoTarget(target)) throw new Error('Refusing to terminate an attached Rhino instance; set RHINO_ALLOW_ATTACHED_RESTART=true only on a dedicated automation host');
  if (await rhinoProcessExists(target)) {
    if (process.platform === 'win32') {
      await execFileAsync('taskkill', ['/F', '/T', '/PID', String(target.processId)], { timeout: 10000 });
    } else {
      process.kill(target.processId, 'SIGKILL');
    }
    if (!(await waitForRhinoExit(target))) throw new Error(`Rhino process ${target.processId} did not exit`);
  }
  const session = sessions.getStore();
  if (session) { session.target = undefined; session.uncertain = false; }
  logger?.info({ target }, 'Managed Rhino process stopped');
}

/**
 * Verify Rhino is healthy by checking rhinocode target discovery and process responding state.
 * Uses `rhinocode list --json` instead of `_SelNone` so health does not depend on command output.
 */
export async function checkRhinoHealth(
  rhinoCodeCli: string,
  logger?: PinoLogger,
  options: { startupProbeGraceMs?: number } = {}
): Promise<boolean> {
  if (!sessions.getStore()) return withRhinoSession(rhinoCodeCli, () => checkRhinoHealth(rhinoCodeCli, logger, options), logger);
  try {
    const targetCount = await getRhinoTargetCount(rhinoCodeCli, logger);

    if (targetCount <= 0) {
      const processExists = await rhinoProcessExists();
      if (processExists) {
        const processResponding = await rhinoProcessResponding(logger);
        if (!processResponding) {
          logger?.info({}, 'Rhino health check failed - process exists but is not responding');
          return false;
        }
      }

      logger?.info({ targetCount, processExists }, 'Rhino health check failed - no targetable Rhino instance');
      if (processExists) {
        logger?.warn(
          {},
          'Rhino process exists but RhinoCode cannot target it. A modal window (autosave/license/update) or script-server startup failure may be blocking automation.'
        );
      }
      return false;
    }

    // On Windows, reject GUI-hung Rhino even if target discovery succeeds.
    const responding = await rhinoProcessResponding(logger);
    if (!responding) {
      logger?.info({}, 'Rhino health check failed - process is not responding');
      return false;
    }

    if (isRhinoExecutionProbeEnabled()) {
      const startupProbeGraceMs = options.startupProbeGraceMs ?? 0;
      const probePassed = await checkRhinoExecutionProbe(rhinoCodeCli, startupProbeGraceMs, logger);
      if (!probePassed) {
        logger?.info({}, 'Rhino health check failed - execution probe did not produce marker file');
        return false;
      }
      const session = sessions.getStore();
      if (session) session.uncertain = false;
    }

    logger?.info({ targetCount }, 'Rhino health check passed');
    return true;
  } catch (err: any) {
    logger?.info({ error: err?.message }, 'Rhino health check failed - not responsive to commands');
    return false;
  }
}

/**
 * Check if Rhino is running and launch if needed.
 * Implements two-phase launch strategy:
 * - Phase 1: 45s polling for normal startup
 * - Phase 2: If failed, kill stuck process and retry with 60s timeout
 *
 * @param rhinoCodeCli - Path to rhinocode binary
 * @param rhinoCli - Path to Rhino executable
 * @param logger - Optional logger for diagnostics
 * @returns Promise<boolean> - true if Rhino is running, false if failed to start
 */
export async function ensureRhinoRunning(
  rhinoCodeCli: string,
  rhinoCli: string,
  logger?: { info: (obj: any, msg?: string) => void; warn: (obj: any, msg?: string) => void }
): Promise<boolean> {
  if (!sessions.getStore()) return withRhinoSession(rhinoCodeCli, () => ensureRhinoRunning(rhinoCodeCli, rhinoCli, logger), logger);
  await discoverRhinoTarget(rhinoCodeCli, logger);
  const startupProbeGraceMs = getRhinoStartupProbeGraceMs();

  const checkHealthDuringStartup = async (): Promise<boolean> => {
    return checkRhinoHealth(rhinoCodeCli, logger, { startupProbeGraceMs });
  };
  const startupFailFastUnhealthyAttempts = getRhinoStartupFailFastUnhealthyAttempts();

  // Launch Rhino via OS-specific command
  const launchRhino = async (): Promise<void> => {
    logger?.info({ rhinoCli }, 'Launching Rhino');
    try {
      const startServerOnLaunch = shouldStartScriptServerOnRhinoLaunch();
      const startupMacro = getRhinoStartupMacro();

      if (process.platform === 'win32') {
        const rhinoArgs = ['/nosplash'];
        if (startServerOnLaunch) {
          rhinoArgs.push(`/runscript=${startupMacro}`);
        }

        logger?.info({ rhinoCli, rhinoArgs, startServerOnLaunch, startupMacro }, 'Launching Rhino with startup args');
        const child = spawn(rhinoCli, rhinoArgs, {
          detached: true,
          stdio: 'ignore',
          windowsHide: true,
        });
        child.on('error', (error) => {
          logger?.warn({ error: error.message }, 'Rhino launch process emitted error');
        });
        child.unref();
      } else {
        const openArgs = ['-a', rhinoCli, '--args', '-nosplash'];
        if (startServerOnLaunch) {
          openArgs.push(`-runscript=${startupMacro}`);
        }
        logger?.info({ rhinoCli, openArgs, startServerOnLaunch, startupMacro }, 'Launching Rhino with startup args');
        await execFileAsync('open', openArgs, { timeout: 5000 });
      }
    } catch (err: any) {
      logger?.warn({ error: err?.message }, 'Launch command completed (this may be normal)');
    }
  };

  // Poll for Rhino to become responsive to commands (uses full health check, not just list)
  const pollForRhino = async (maxAttempts: number, delayMs: number): Promise<boolean> => {
    let unhealthyWhileProcessExists = 0;

    for (let attempt = 1; attempt <= maxAttempts; attempt++) {
      await new Promise(resolve => setTimeout(resolve, delayMs));
      const responding = await checkRhinoHealth(rhinoCodeCli, logger, { startupProbeGraceMs });
      const processExists = await rhinoProcessExists();
      let processResponding: boolean | null = null;

      if (!responding && processExists) {
        processResponding = await rhinoProcessResponding(logger);
        if (!processResponding) {
          unhealthyWhileProcessExists += 1;
        } else {
          unhealthyWhileProcessExists = 0;
        }
      } else {
        unhealthyWhileProcessExists = 0;
      }

      logger?.info(
        {
          attempt,
          maxAttempts,
          responding,
          processExists,
          processResponding,
          unhealthyWhileProcessExists,
          startupProbeGraceMs,
          startupFailFastUnhealthyAttempts
        },
        'Polling for Rhino'
      );

      // Optional fail-fast for clearly hung Rhino windows. Disabled by default
      // (0) so cold startup jitter does not trigger needless kill/relaunch loops.
      if (
        startupFailFastUnhealthyAttempts > 0 &&
        !responding &&
        unhealthyWhileProcessExists >= startupFailFastUnhealthyAttempts
      ) {
        logger?.warn(
          { attempt, unhealthyWhileProcessExists, startupFailFastUnhealthyAttempts },
          'Rhino process appears hung during startup - failing early by configuration'
        );
        return false;
      }

      if (responding) {
        recordManagedTarget(await sessionTarget(rhinoCodeCli, logger));
        return true;
      }
    }
    return false;
  };

  // Main logic: Check if already running, then implement launch strategy
  logger?.info('Checking if Rhino is running');

  if (await checkHealthDuringStartup()) {
    logger?.info('Rhino is already running and responding');
    return true;
  }

  // If Rhino is unhealthy but a process exists, wait once and re-check before killing.
  // This keeps startup responsive while avoiding aggressive kill/relaunch churn.
  if (await rhinoProcessExists()) {
    logger?.warn({ startupProbeGraceMs }, 'Rhino process detected but not healthy yet - applying startup grace before pre-launch kill');
    await new Promise(resolve => setTimeout(resolve, startupProbeGraceMs));

    if (await checkHealthDuringStartup()) {
      logger?.info('Rhino became healthy during startup grace window');
      return true;
    }

    logger?.warn('Rhino process still unhealthy after startup grace - killing before launch');
    await killRhinoProcess(rhinoCodeCli, logger);
    await new Promise(resolve => setTimeout(resolve, 2000)); // Wait for cleanup
  }

  // Phase 1: Normal launch with 45s timeout
  logger?.info('Phase 1: Launching Rhino (45s polling)');
  await launchRhino();

  if (await pollForRhino(9, 5000)) { // 9 attempts x 5s = 45s
    logger?.info('Phase 1: Rhino started successfully');
    return true;
  }

  // Phase 1 failed - check if process is stuck
  logger?.warn('Phase 1 failed: Rhino did not respond within 45s');

  if (await rhinoProcessExists()) {
    logger?.warn('Rhino process detected but not responding - killing for recovery');
    await killRhinoProcess(rhinoCodeCli, logger);
    await new Promise(resolve => setTimeout(resolve, 2000)); // Wait for cleanup
  }

  // Phase 2: Recovery launch with 60s timeout
  logger?.info('Phase 2: Recovery launch (60s polling)');
  await launchRhino();

  if (await pollForRhino(12, 5000)) { // 12 attempts × 5s = 60s
    logger?.info('Phase 2: Rhino started successfully after recovery');
    return true;
  }

  logger?.warn('Phase 2 failed: Rhino did not start after recovery attempt');
  return false;
}

/**
 * Politely close Rhino: send `-_Exit N`, fall back to force-kill if needed.
 * Safe to call when Rhino isn't running (returns quickly). Used by:
 *   - pipeline end-of-job shutdown
 *   - processor poll loop when the keep-warm lease expires
 */
export async function closeRhino(
  rhinoCodeCli: string,
  logger?: PinoLogger
): Promise<void> {
  if (!sessions.getStore()) return withRhinoSession(rhinoCodeCli, () => closeRhino(rhinoCodeCli, logger), logger);
  // Skip the exit command if no process is even running.
  if (!(await rhinoProcessExists())) {
    logger?.info({}, 'Rhino not running; nothing to close');
    return;
  }

  const target = sessions.getStore()?.target ?? await discoverRhinoTarget(rhinoCodeCli, logger);
  if (!target || !canManageRhinoTarget(target)) {
    logger?.warn({ target }, 'Leaving attached Rhino open; shutdown is restricted to managed instances');
    return;
  }
  try {
    // -_Exit N skips the unsaved-changes prompt.
    await executeRhinoCommand(rhinoCodeCli, '-_Exit N', { timeout: 30_000 }, logger);
    logger?.info({}, 'Rhino exit command sent');
    await new Promise((r) => setTimeout(r, 2000));
    if (await rhinoProcessExists(target)) {
      logger?.warn({}, 'Rhino still running after Exit command - force killing');
      await killRhinoProcess(rhinoCodeCli, logger);
      await new Promise((r) => setTimeout(r, 1000));
      logger?.info({}, 'Rhino force killed');
    } else {
      const session = sessions.getStore();
      if (session) { session.target = undefined; session.uncertain = false; }
      logger?.info({}, 'Rhino exited cleanly');
    }
  } catch (exitErr: any) {
    logger?.warn({ error: exitErr?.message }, 'Rhino exit command failed - falling back to kill');
    await killRhinoProcess(rhinoCodeCli, logger);
  }
}

// Re-exported so the processor can probe Rhino state without poking pipeline internals.
export async function isRhinoRunning(): Promise<boolean> {
  return rhinoProcessExists();
}
