import fs from 'node:fs';
import { StringDecoder } from 'node:string_decoder';

export type RunFailureReason = 'failure' | 'no-progress' | 'inactivity' | 'max';

export class RhinoRunError extends Error {
  constructor(public readonly reason: RunFailureReason, message: string) {
    super(message);
    this.name = 'RhinoRunError';
  }
}

export interface RunMonitorOptions {
  logPath: string;
  successMarker?: string;
  failureMarker?: string;
  outputReady?: () => boolean;
  onLog?: (text: string) => void;
  onProgress?: (progress: { elapsedMs: number; inactiveMs: number; sawProgress: boolean }) => void;
  maxTimeoutMs: number;
  noProgressTimeoutMs: number;
  inactivityTimeoutMs: number;
  pollMs?: number;
  signal?: AbortSignal;
}

function positiveTimeout(value: number, name: string): number {
  if (!Number.isFinite(value) || value <= 0) throw new Error(`${name} must be a positive number`);
  return value;
}

/** Follow Rhino-side progress until explicit completion and validated output agree. */
export async function monitorRhinoRun(options: RunMonitorOptions): Promise<void> {
  const maxTimeoutMs = positiveTimeout(options.maxTimeoutMs, 'maxTimeoutMs');
  const noProgressTimeoutMs = positiveTimeout(options.noProgressTimeoutMs, 'noProgressTimeoutMs');
  const inactivityTimeoutMs = positiveTimeout(options.inactivityTimeoutMs, 'inactivityTimeoutMs');
  const pollMs = positiveTimeout(options.pollMs ?? 150, 'pollMs');
  const successMarker = options.successMarker ?? '[PIPELINE_RESULT:SUCCESS]';
  const failureMarker = options.failureMarker ?? '[PIPELINE_RESULT:FAILURE]';
  const start = performance.now();
  let lastActivity = start;
  let lastProgress = -Infinity;
  let offset = 0;
  let decoder = new StringDecoder('utf8');
  let pending = '';
  let succeeded = false;
  let failed = false;
  let sawProgress = false;

  while (true) {
    options.signal?.throwIfAborted();
    let descriptor: number | undefined;
    try {
      descriptor = fs.openSync(options.logPath, 'r');
      const size = fs.fstatSync(descriptor).size;
      if (size < offset) {
        offset = 0;
        pending = '';
        succeeded = false;
        decoder = new StringDecoder('utf8');
      }
      while (offset < size) {
        const buffer = Buffer.alloc(Math.min(size - offset, 64 * 1024));
        const count = fs.readSync(descriptor, buffer, 0, buffer.length, offset);
        if (count === 0) break;
        offset += count;
        const text = decoder.write(buffer.subarray(0, count));
        options.onLog?.(text);
        const records = (pending + text).split('\n');
        pending = records.pop() ?? '';
        for (const record of records) {
          if (record.includes(failureMarker)) failed = true;
          if (record.includes(successMarker)) succeeded = true;
        }
        sawProgress = true;
        lastActivity = performance.now();
      }
    } catch (error: any) {
      if (error?.code !== 'ENOENT') throw error;
    } finally {
      if (descriptor !== undefined) fs.closeSync(descriptor);
    }

    if (failed) throw new RhinoRunError('failure', 'Rhino reported failure; see the run log for details');
    if (succeeded && (options.outputReady?.() ?? true)) return;

    const now = performance.now();
    const elapsedMs = now - start;
    const inactiveMs = now - lastActivity;
    if (elapsedMs >= maxTimeoutMs) {
      throw new RhinoRunError('max', `Rhino exceeded its ${maxTimeoutMs}ms run deadline`);
    }
    if (!sawProgress && elapsedMs >= noProgressTimeoutMs) {
      throw new RhinoRunError('no-progress', `No Rhino progress detected after ${noProgressTimeoutMs}ms`);
    }
    if (sawProgress && inactiveMs >= inactivityTimeoutMs) {
      throw new RhinoRunError('inactivity', `No Rhino activity detected for ${inactivityTimeoutMs}ms`);
    }
    if (now - lastProgress >= 5000) {
      options.onProgress?.({ elapsedMs, inactiveMs, sawProgress });
      lastProgress = now;
    }
    await new Promise(resolve => setTimeout(resolve, pollMs));
  }
}