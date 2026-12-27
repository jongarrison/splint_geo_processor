import fs from 'node:fs';
import os from 'node:os';
import { randomUUID } from 'node:crypto';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);
const host = os.hostname();

type LockLogger = { warn: (context: object, message: string) => void };
interface ProcessIdentity {
  pid: number;
  start: string | null;
}

interface LockRecord {
  version: 1;
  id: string;
  host: string;
  owner: ProcessIdentity;
  startedAt: string;
  targets: ProcessIdentity[];
  status: 'active' | 'completion-unconfirmed';
}

export class RhinoSessionLockedError extends Error {
  constructor(lockPath: string, reason: string) {
    super(`Rhino is locked: ${lockPath}. ${reason}`);
    this.name = 'RhinoSessionLockedError';
  }
}

function hasCode(error: unknown, code: string): boolean {
  return error instanceof Error && 'code' in error && error.code === code;
}

function isProcessIdentity(value: unknown): value is ProcessIdentity {
  return typeof value === 'object' && value !== null && 'pid' in value &&
    typeof value.pid === 'number' && Number.isSafeInteger(value.pid) && value.pid > 0 && value.pid <= 0x7fffffff &&
    'start' in value && (value.start === null || (typeof value.start === 'string' && value.start.length > 0));
}

function parseRecord(contents: string): LockRecord | undefined {
  let record: unknown;
  try { record = JSON.parse(contents); }
  catch (error) {
    if (error instanceof SyntaxError) return undefined;
    throw error;
  }
  if (typeof record !== 'object' || record === null || !('version' in record) || record.version !== 1 ||
      !('id' in record) || typeof record.id !== 'string' || !/^[0-9a-f-]{36}$/.test(record.id) ||
      !('host' in record) || record.host !== host || !('owner' in record) || !isProcessIdentity(record.owner) ||
      !('startedAt' in record) || typeof record.startedAt !== 'string' ||
      !('status' in record) || (record.status !== 'active' && record.status !== 'completion-unconfirmed') ||
      !('targets' in record) || !Array.isArray(record.targets) || !record.targets.every(isProcessIdentity)) {
    return undefined;
  }
  const { id, owner, startedAt, status, targets } = record;
  return { version: 1, id, host, owner, startedAt, status, targets };
}

function readLock(lockPath: string): string | undefined {
  try { return fs.readFileSync(lockPath, 'utf8'); }
  catch (error) {
    if (hasCode(error, 'ENOENT')) return undefined;
    throw error;
  }
}

async function processStart(pid: number, logger?: LockLogger): Promise<string | null> {
  try {
    const { stdout } = process.platform === 'win32'
      ? await execFileAsync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command',
        `(Get-Process -Id ${pid} -ErrorAction Stop).StartTime.ToUniversalTime().Ticks`], { timeout: 5000, windowsHide: true })
      : await execFileAsync('ps', ['-p', String(pid), '-o', 'lstart='], {
        timeout: 5000, env: { ...process.env, LC_ALL: 'C', TZ: 'UTC' },
      });
    return stdout.trim() || null;
  } catch (error) {
    logger?.warn({ pid, error }, 'Could not verify process start time for Rhino lock recovery');
    return null;
  }
}

async function processIsGone(identity: ProcessIdentity, logger?: LockLogger): Promise<boolean> {
  try { process.kill(identity.pid, 0); }
  catch (error) {
    if (hasCode(error, 'ESRCH')) return true;
    logger?.warn({ pid: identity.pid, error }, 'Could not verify process liveness for Rhino lock recovery');
    return false;
  }
  if (identity.start === null) return false;
  const currentStart = await processStart(identity.pid, logger);
  return currentStart !== null && currentStart !== identity.start;
}

function createLock(lockPath: string, record: LockRecord): boolean {
  let fd: number;
  try { fd = fs.openSync(lockPath, 'wx'); }
  catch (error) {
    if (hasCode(error, 'EEXIST')) return false;
    throw error;
  }
  try { fs.writeFileSync(fd, JSON.stringify(record)); }
  finally { fs.closeSync(fd); }
  return true;
}

async function reclaimLock(lockPath: string, logger?: LockLogger): Promise<void> {
  const contents = readLock(lockPath);
  if (contents === undefined) return;
  const record = parseRecord(contents);
  if (!record || (record.status === 'completion-unconfirmed' && record.targets.length === 0)) {
    throw new RhinoSessionLockedError(lockPath, 'The previous run cannot be identified. Verify the launcher and Rhino run have stopped before removing this lock.');
  }
  if (record.status === 'active' && !(await processIsGone(record.owner, logger))) {
    throw new RhinoSessionLockedError(lockPath, `Launcher PID ${record.owner.pid} may still own the session.`);
  }
  for (const target of record.targets) {
    if (!(await processIsGone(target, logger))) {
      throw new RhinoSessionLockedError(lockPath, `Rhino PID ${target.pid} may still be running the previous job. Close that Rhino process to allow automatic recovery.`);
    }
  }

  // Only one contender may unlink this generation; recheck in case it was already replaced.
  const claim = `${lockPath}.${record.id}.reclaim`;
  let fd: number;
  try { fd = fs.openSync(claim, 'wx'); }
  catch (error) {
    if (hasCode(error, 'EEXIST')) {
      throw new RhinoSessionLockedError(lockPath, `Recovery is already in progress. If interrupted, verify no recovery is running before removing ${claim}.`);
    }
    throw error;
  }
  try {
    fs.closeSync(fd);
    if (readLock(lockPath) !== contents) return;
    fs.unlinkSync(lockPath);
    logger?.warn({ lockPath, previousSession: record }, 'Reclaimed abandoned Rhino session lock');
  } finally { fs.unlinkSync(claim); }
}

let launcherStart: Promise<string | null> | undefined;

export async function acquireRhinoLock(lockPath: string, id: string, logger?: LockLogger) {
  const owner = { pid: process.pid, start: await (launcherStart ??= processStart(process.pid, logger)) };
  const record: LockRecord = {
    version: 1, id, host, owner, startedAt: new Date().toISOString(), targets: [], status: 'active',
  };
  if (!createLock(lockPath, record)) {
    await reclaimLock(lockPath, logger);
    if (!createLock(lockPath, record)) {
      throw new RhinoSessionLockedError(lockPath, 'Another launcher acquired the session during recovery.');
    }
  }

  function publish(): void {
    const pending = `${lockPath}.${randomUUID()}.tmp`;
    try {
      fs.writeFileSync(pending, JSON.stringify(record), { flag: 'wx' });
      fs.renameSync(pending, lockPath);
    } finally { fs.rmSync(pending, { force: true }); }
  }

  let released = false;
  return {
    async recordDispatch(pid: number, signal?: AbortSignal): Promise<void> {
      if (released) throw new Error('Cannot dispatch after the Rhino session has ended');
      const start = await processStart(pid, logger);
      if (released) throw new Error('Cannot dispatch after the Rhino session has ended');
      signal?.throwIfAborted();
      if (record.targets.some(target => target.pid === pid && target.start === start)) return;
      record.targets.push({ pid, start });
      publish();
    },
    release(uncertain: boolean): void {
      released = true;
      if (!uncertain) {
        fs.unlinkSync(lockPath);
        return;
      }
      record.status = 'completion-unconfirmed';
      publish();
      logger?.warn({ lockPath, targets: record.targets }, 'Rhino completion unconfirmed; retaining safety lock');
    },
  };
}
