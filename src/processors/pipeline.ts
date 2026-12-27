import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile, exec } from 'node:child_process';
import { promisify } from 'node:util';
const execFileAsync = promisify(execFile);
const execAsync = promisify(exec);

// ES module equivalent of __dirname
const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

/**
 * Wait until a file is fully written and readable by a freshly-opened handle.
 *
 * Guards against a write/visibility race: a large geometry file can be visible to
 * this process (size already validated) yet not stably readable by a newly-spawned
 * child process. Observed on the Azure Windows host, where the large SizingRings
 * 3mf (~2.3MB) intermittently failed slicing with CLI_FILE_NOTFOUND (-3) while
 * small files sliced fine. Requires the size to hold steady across consecutive
 * polls and confirms the file can actually be opened for reading.
 *
 * @returns true when the file is stable and readable, false on timeout.
 */
async function waitForFileStableAndReadable(
  filePath: string,
  logger?: { info: (obj: any, msg?: string) => void; warn: (obj: any, msg?: string) => void },
  timeoutMs = 15_000
): Promise<boolean> {
  const start = Date.now();
  const pollMs = 150;
  const requiredStableChecks = 3; // consecutive equal, non-zero sizes
  let lastSize = -1;
  let stableCount = 0;

  while (Date.now() - start < timeoutMs) {
    let size = -1;
    try {
      size = fs.statSync(filePath).size;
    } catch {
      size = -1; // not visible yet
    }

    if (size > 0 && size === lastSize) {
      stableCount++;
      if (stableCount >= requiredStableChecks) {
        // Final gate: confirm a fresh read handle can open the file. This mirrors
        // what a newly-spawned child process does and catches transient locks
        // (e.g. antivirus scanning a just-created large file).
        try {
          const fd = fs.openSync(filePath, 'r');
          const probe = Buffer.alloc(1);
          fs.readSync(fd, probe, 0, 1, 0);
          fs.closeSync(fd);
          logger?.info({ filePath, size, waitMs: Date.now() - start }, 'Geometry file confirmed stable and readable');
          return true;
        } catch (err: any) {
          // Not yet readable (locked); reset and keep polling.
          stableCount = 0;
          logger?.warn({ filePath, error: err?.message }, 'Geometry file not yet readable (locked?) - retrying');
        }
      }
    } else {
      stableCount = 0;
      lastSize = size;
    }

    await new Promise(r => setTimeout(r, pollMs));
  }

  logger?.warn({ filePath, timeoutMs }, 'Timed out waiting for geometry file to become stable and readable');
  return false;
}

import { runRhinoOperation, ensureRhinoRunning, closeRhino, killRhinoProcess, withRhinoSession, isRhinoRunUncertain } from '../rhino/manager.js';
export { executeRhinoCodeCli, executeRhinoCommand, ensureRhinoRunning, closeRhino, isRhinoRunning, killRhinoProcess } from '../rhino/manager.js';

// ===========================
// Pipeline Types & Main Function
// ===========================

export interface PipelineInputs {
  id: string;
  algorithm: string;
  params: any;
  ghScriptsDir: string;
  outboxDir: string;
  baseName: string;
  inboxJsonPath: string;
  rhinoCli?: string;
  rhinoCodeCli?: string;
  bambuCli?: string;
  dryRun?: boolean;
  keepRhinoAlive?: boolean;  // If true, skip Rhino shutdown after job (dedicated license)
  // Optional structured logger and per-job log function
  logger?: { info: (obj: any, msg?: string) => void; warn: (obj: any, msg?: string) => void };
  jobLog?: (level: 'info' | 'warn', message: string, extra?: any) => void;
}

export interface PipelineOutputs {
  geometryPath: string;  // STL/3MF/OBJ path
  printPath?: string;    // 3MF with gcode (optional)
  sliceDurationSeconds?: number; // Bambu slicer wall-clock time
}

export async function runPipeline(input: PipelineInputs): Promise<PipelineOutputs> {
  return withRhinoSession(input.rhinoCodeCli || 'dry-run', () => runPipelineInSession(input), input.logger);
}

export function geometryDeadlineMs(algorithm: string, params: unknown, baseMs: number): number {
  if (algorithm !== 'InfinityFlex2') return baseMs;
  try {
    const decoded = typeof params === 'string' ? JSON.parse(params) : params;
    const splints = decoded?.splints;
    if (Array.isArray(splints) && splints.length >= 2 && splints.length <= 18) {
      return baseMs + (splints.length - 1) * 30_000;
    }
  } catch {
    return baseMs;
  }
  return baseMs;
}

async function runPipelineInSession(input: PipelineInputs): Promise<PipelineOutputs> {
  // Use baseName from caller -- it matches the inbox JSON filename stem,
  // which the GH Python script uses as jobname for output files.
  const base = input.baseName;
  const geometryCandidates = [
    path.join(input.outboxDir, `${base}.stl`),
    path.join(input.outboxDir, `${base}.3mf`),
    path.join(input.outboxDir, `${base}.obj`),
  ];
  let geometryPath = geometryCandidates[0];
  const printPath = path.join(input.outboxDir, `${base}.gcode.3mf`);
  let pipelineError: Error | null = null;
  let shouldResetRhinoAfterFailure = false;

  const logInfo = (msg: string, extra?: any) => {
    input.logger?.info(extra || {}, msg);
    if (input.jobLog) input.jobLog('info', msg, extra);
  };
  const logWarn = (msg: string, extra?: any) => {
    input.logger?.warn(extra || {}, msg);
    if (input.jobLog) input.jobLog('warn', msg, extra);
  };

  const clearPipelineAttemptArtifacts = () => {
    const attemptArtifacts = [
      ...geometryCandidates,
      path.join(input.outboxDir, `${base}.meta.json`),
      path.join(input.outboxDir, 'log.txt')
    ];

    for (const artifact of attemptArtifacts) {
      try {
        if (fs.existsSync(artifact)) {
          fs.unlinkSync(artifact);
        }
      } catch (err: any) {
        logWarn('Failed to clear pipeline artifact before attempt', { artifact, error: err?.message });
        throw new Error(`Cannot safely start Rhino with stale artifacts: ${artifact}`, { cause: err });
      }
    }
  };

  if (input.dryRun) {
    // Produce tiny dummy files to exercise the flow
    fs.writeFileSync(geometryPath, 'solid dryrun\nendsolid dryrun\n');
    fs.writeFileSync(printPath, '3mf-dryrun');
    logInfo('DRY_RUN wrote placeholder files', { geometryPath, printPath });
    return { geometryPath, printPath };
  }

  // Resolve generator script path. Prefer {algorithm}.py (rhinocode script) over {algorithm}.gh
  // (GrasshopperPlayer): a runner .py bypasses Grasshopper entirely and keeps the algorithm as
  // plain, diffable Python. Falling back to .gh keeps every existing algorithm working unchanged.
  const pyScriptAbs = path.resolve(path.join(input.ghScriptsDir, `${input.algorithm}.py`));
  const ghScriptAbs = path.resolve(path.join(input.ghScriptsDir, `${input.algorithm}.gh`));
  let scriptKind: 'py' | 'gh';
  let scriptAbs: string;
  if (fs.existsSync(pyScriptAbs)) {
    scriptKind = 'py';
    scriptAbs = pyScriptAbs;
  } else if (fs.existsSync(ghScriptAbs)) {
    scriptKind = 'gh';
    scriptAbs = ghScriptAbs;
  } else {
    const errorMsg = `Generator script not found: neither ${pyScriptAbs} nor ${ghScriptAbs} exists. Ensure one exists under splint_geo_processor/generators/ or set GH_SCRIPTS_DIR.`;
    logWarn(errorMsg);
    throw new Error(errorMsg);
  }
  logInfo('Resolved generator script', { scriptKind, scriptAbs });

  // Rhino/Grasshopper step
  const rhinoCliPath = input.rhinoCli;
  if (!rhinoCliPath) {
    const errorMsg = 'RHINO_CLI not configured and DRY_RUN is false';
    logWarn(errorMsg);
    throw new Error(errorMsg);
  }
  const rhinoCodeCliPath = input.rhinoCodeCli;
  if (!rhinoCodeCliPath) {
    const errorMsg = 'RHINOCODE_CLI not configured and DRY_RUN is false';
    logWarn(errorMsg);
    throw new Error(errorMsg);
  }

  // Ensure Rhino is running using centralized function
  logInfo('Ensuring Rhino is running');
  const rhinoRunning = await ensureRhinoRunning(
    rhinoCodeCliPath,
    rhinoCliPath,
    input.logger
  );

  if (!rhinoRunning) {
    throw new Error('Rhino did not start successfully after launch attempts');
  }

  const runGrasshopperAttempt = async (attemptNumber: number): Promise<{ error: Error | null; lockLikely: boolean }> => {
    clearPipelineAttemptArtifacts();
    const ghLogPath = path.join(input.outboxDir, 'log.txt');
    try {

      // Dispatch: .py runs directly via `rhinocode script`; .gh runs via GrasshopperPlayer.
      // Both paths write to the same log.txt / .meta.json so the poll loop below is identical.
      const execEnv = {
        ...process.env,
        SF_JOB_BASENAME: base,
        SF_OUTBOX_DIR: input.outboxDir,
        SF_INBOX_JSON: (input as any).inboxJsonPath || '',
        SF_PARAMS_JSON: typeof input.params === 'string' ? input.params : JSON.stringify(input.params ?? {})
      } as NodeJS.ProcessEnv;

      const args = scriptKind === 'py' ? ['script', scriptAbs] : ['command', `-_GrasshopperPlayer "${scriptAbs}"`];
      logInfo('exec', { args, attemptNumber });
      const { stdout, stderr } = await runRhinoOperation(rhinoCodeCliPath, args, {
        logPath: ghLogPath,
        maxTimeoutMs: geometryDeadlineMs(input.algorithm, input.params, Number(process.env.GH_MAX_TIMEOUT_MS || 120_000)),
        noProgressTimeoutMs: Number(process.env.GH_NO_PROGRESS_TIMEOUT_MS || 30_000),
        inactivityTimeoutMs: Number(process.env.GH_INACTIVITY_TIMEOUT_MS || 90_000),
        outputReady: () => {
          for (const candidate of geometryCandidates) {
            try {
              const stats = fs.statSync(candidate);
              if (stats.isFile() && stats.size >= 200) { geometryPath = candidate; return true; }
            } catch { /* Output is not visible yet. */ }
          }
          return false;
        },
        onProgress: progress => logInfo('Waiting for Rhino output', { attemptNumber, ...progress }),
      }, { timeout: 10 * 60_000, env: execEnv }, input.logger);
      if (stdout.trim()) logInfo('stdout (rhinocode command)', { stdout: stdout.substring(0, 2000), attemptNumber });
      if (stderr.trim()) logWarn('stderr (rhinocode command)', { stderr: stderr.substring(0, 2000), attemptNumber });
      logInfo('Geometry output validated after explicit Rhino success', { geometryPath, attemptNumber });
      return { error: null, lockLikely: false };
    } catch (error: any) {
      logWarn('Rhino generation attempt failed', { error: error.message, attemptNumber });
      return { error, lockLikely: isRhinoRunUncertain() };
    } finally {
      if (fs.existsSync(ghLogPath)) {
        try {
          const ghLogContent = fs.readFileSync(ghLogPath, 'utf-8');
          if (ghLogContent.trim()) {
            const formattedLog = '\n' +
              '================== RHINO LOG START ==================\n' +
              ghLogContent +
              '\n=================== RHINO LOG END ===================\n';
            logInfo(formattedLog.substring(0, 20000));
          }
        } catch (err: any) {
          logWarn('Failed to read Grasshopper log.txt', { error: err?.message, attemptNumber });
        }
      }

    }
  };

  const maxGrasshopperAttempts = 2;
  for (let attemptNumber = 1; attemptNumber <= maxGrasshopperAttempts; attemptNumber++) {
    const attemptResult = await runGrasshopperAttempt(attemptNumber);
    pipelineError = attemptResult.error;

    if (!pipelineError) {
      break;
    }

    if (!attemptResult.lockLikely || attemptNumber >= maxGrasshopperAttempts) {
      shouldResetRhinoAfterFailure = attemptResult.lockLikely;
      break;
    }

    shouldResetRhinoAfterFailure = true;
    logWarn('Detected likely Rhino locked state - forcing Rhino restart before retry', { attemptNumber });
    await killRhinoProcess(rhinoCodeCliPath, input.logger);
    await new Promise((r) => setTimeout(r, 2000));

    const restarted = await ensureRhinoRunning(rhinoCodeCliPath, rhinoCliPath, input.logger);
    if (!restarted) {
      pipelineError = new Error('Rhino restart failed after detecting likely locked state');
      break;
    }
  }

  // End-of-job Rhino shutdown.
  // Keep Rhino warm if (a) caller asked us to AND (b) we didn't just recover
  // from a locked-state failure (a fresh process is safer in that case).
  if (!input.keepRhinoAlive || (pipelineError && shouldResetRhinoAfterFailure)) {
    if (pipelineError && shouldResetRhinoAfterFailure) {
      logWarn('Resetting Rhino after locked-state failure (overriding keepRhinoAlive=true)');
    } else {
      logInfo('Closing Rhino (keepRhinoAlive=false)');
    }
    await closeRhino(rhinoCodeCliPath, input.logger);
  } else {
    logInfo('Keeping Rhino alive for next job (keepRhinoAlive=true)');
  }

  // If geometry validation failed, throw now (after Rhino cleanup)
  if (pipelineError) {
    throw pipelineError;
  }

  // Bambu Studio step (real CLI)
  let sliceDurationSeconds: number | undefined;
  if (input.bambuCli) {

    // Close the write/visibility race that intermittently caused Bambu to fail
    // with CLI_FILE_NOTFOUND on the large SizingRings 3mf: ensure the geometry
    // file is fully flushed and openable by a fresh handle before launching Bambu.
    const geometryReady = await waitForFileStableAndReadable(geometryPath, input.logger);
    if (!geometryReady) {
      throw new Error(`Geometry file not stable/readable before slicing: ${geometryPath}`);
    }

    const machineSettingsPath = path.join(__dirname, '../../printer-settings/machine/machine-final.json');
    const processSettingsPath = path.join(__dirname, '../../printer-settings/process/process-final.json');
    const filamentSettingsPath = path.join(__dirname, '../../printer-settings/filament/filament-final.json');
    const settingsJson = `${machineSettingsPath};${processSettingsPath}`;
    const filamentJson = `${filamentSettingsPath}`;

    const args = [
      '--orient', '1',
      '--arrange', '1',
      '--curr-bed-type', 'Textured PEI Plate',  // Must match string key in s_keys_map_BedType (PrintConfig.cpp line 723)
      '--load-settings', settingsJson,
      '--load-filaments', filamentJson,  // Single filament -> virtual slot 0 (runtime mapping via ams_mapping, see ../../agent-notes/ams_mapping_and_slicing.md)
      '--slice', '0',
      '--debug', '2',
      '--outputdir', input.outboxDir,  // Bambu writes result.json here (else CWD); makes per-job capture deterministic
      '--export-3mf', path.basename(printPath),  // Bambu joins outputdir + this; must be a bare filename or the path doubles
      geometryPath
    ];

    // Log full command
    const prettyArgs = args.map(a => (a.includes(' ') ? `"${a}"` : a)).join(' ');
    logInfo('execFile Bambu CLI: ', { cmd: `${input.bambuCli} ${prettyArgs}` });

    // Slicing is normally seconds; fail fast on hangs (e.g. UI dialogs blocking
    // the CLI like the update-available popup or GLFW/OpenGL init failures).
    const BAMBU_TIMEOUT_MS = 3 * 60_000;
    const resultJsonPath = path.join(input.outboxDir, 'result.json');

    // Bambu occasionally fails for transient reasons unrelated to the geometry
    // itself -- e.g. CLI_FILE_NOTFOUND (-3) from an antivirus/lock race on a
    // freshly-written large 3mf (see waitForFileStableAndReadable above), or a
    // one-off CLI hiccup. Retrying the slice alone is cheap (seconds) compared to
    // re-running the whole Grasshopper generation, so give it a few attempts
    // before failing the job.
    const maxBambuAttempts = 3;
    const bambuRetryDelayMs = 3000;
    let bambuError: Error | null = null;

    for (let bambuAttempt = 1; bambuAttempt <= maxBambuAttempts; bambuAttempt++) {
      bambuError = null;
      // Clear artifacts from a previous failed attempt so printOk/result.json
      // checks below reflect only this attempt.
      try { if (fs.existsSync(printPath)) fs.unlinkSync(printPath); } catch { /* best-effort */ }
      try { if (fs.existsSync(resultJsonPath)) fs.unlinkSync(resultJsonPath); } catch { /* best-effort */ }

      const sliceStart = Date.now();
      let bambuStdout = '';
      let bambuStderr = '';
      let bambuErr: any = null;
      try {
        const result = await execFileAsync(input.bambuCli, args, {
          timeout: BAMBU_TIMEOUT_MS,
          killSignal: 'SIGKILL', // SIGTERM is unreliable on Windows GUI hangs
          maxBuffer: 16 * 1024 * 1024,
        });
        bambuStdout = result.stdout ?? '';
        bambuStderr = result.stderr ?? '';
      } catch (err: any) {
        bambuErr = err;
        bambuStdout = err?.stdout ?? '';
        bambuStderr = err?.stderr ?? '';
      }
      sliceDurationSeconds = (Date.now() - sliceStart) / 1000;

      // Capture Bambu's own result.json (written to --outputdir) before the next job
      // overwrites it. It carries the authoritative return_code and error_string
      // (e.g. CLI_FILE_NOTFOUND=-3), which are far more useful than the opaque OS exit
      // code from execFile. Preserve a per-job copy so it survives and gets archived.
      let bambuResultCode: number | undefined;
      let bambuResultError: string | undefined;
      try {
        if (fs.existsSync(resultJsonPath)) {
          const parsed = JSON.parse(fs.readFileSync(resultJsonPath, 'utf-8'));
          bambuResultCode = typeof parsed?.return_code === 'number' ? parsed.return_code : undefined;
          bambuResultError = typeof parsed?.error_string === 'string' ? parsed.error_string : undefined;
          fs.copyFileSync(resultJsonPath, path.join(input.outboxDir, `${base}.slice-result.json`));
          logInfo('Bambu result.json captured', { returnCode: bambuResultCode, errorString: bambuResultError, attempt: bambuAttempt });
        } else {
          logWarn('Bambu result.json not found after slice', { resultJsonPath, attempt: bambuAttempt });
        }
      } catch (err: any) {
        logWarn('Failed to read/parse Bambu result.json', { error: err?.message, resultJsonPath, attempt: bambuAttempt });
      }

      if (bambuStdout.trim()) logInfo('stdout (bambu)', { stdout: bambuStdout.substring(0, 2000) });
      if (bambuStderr.trim()) logWarn('stderr (bambu)', { stderr: bambuStderr.substring(0, 2000) });

      // On timeout, ensure no orphan bambu-studio.exe is left behind blocking the
      // next job's slot or filesystem locks.
      const timedOut = bambuErr?.killed === true || bambuErr?.signal === 'SIGKILL' || bambuErr?.signal === 'SIGTERM';
      if (timedOut) {
        logWarn(`Bambu CLI exceeded ${BAMBU_TIMEOUT_MS / 1000}s timeout - force killing any survivors`);
        try {
          if (process.platform === 'win32') {
            await execAsync('taskkill /F /T /IM bambu-studio.exe', { timeout: 10_000 });
          } else {
            await execAsync('pkill -9 -i bambu-studio', { timeout: 10_000 });
          }
        } catch { /* best-effort */ }
      }

      // Classify known hostile failure modes from stderr so the error surfaced to
      // the factory carries an actionable name, not just "Bambu failed".
      const haystack = `${bambuStdout}\n${bambuStderr}`;
      const knownFailures: Array<{ pattern: RegExp; label: string; hint?: string }> = [
        {
          pattern: /WGL: Failed to create OpenGL context|Failed to create GLFW window/i,
          label: 'OpenGL/GLFW init failed',
          hint: 'Bambu Studio could not create a window. Often caused by an interactive popup (e.g. "update available") that consumed the GL context. Try launching Bambu Studio interactively once to dismiss any pending dialog, then disable auto-update under Help > Settings.',
        },
        {
          pattern: /update.*available/i,
          label: 'Bambu update prompt blocked CLI',
          hint: 'Disable auto-update in Bambu Studio settings.',
        },
      ];
      const matchedFailures = knownFailures.filter(k => k.pattern.test(haystack));

      // Verify the print file actually landed. Bambu can exit 0 without producing
      // output when a hostile dialog is involved, so existence is the real gate.
      const printOk = fs.existsSync(printPath) && fs.statSync(printPath).size > 0;

      if (bambuErr || !printOk) {
        const reasons: string[] = [];
        if (timedOut) {
          reasons.push(`Bambu CLI timed out after ${BAMBU_TIMEOUT_MS / 1000}s`);
        } else if (bambuErr) {
          const code = bambuErr.code ?? bambuErr.exitCode;
          reasons.push(`Bambu CLI exited with error${code !== undefined ? ` (code=${code})` : ''}: ${bambuErr.message || 'unknown'}`);
        } else if (!printOk) {
          reasons.push('Bambu CLI exited cleanly but produced no print file');
        }
        // Surface Bambu's authoritative failure reason from result.json when present.
        if (bambuResultCode !== undefined || bambuResultError) {
          reasons.push(`Bambu result.json: return_code=${bambuResultCode ?? 'unknown'}${bambuResultError ? `, error_string="${bambuResultError}"` : ''}`);
        }
        for (const m of matchedFailures) {
          reasons.push(`Detected: ${m.label}${m.hint ? ' -- ' + m.hint : ''}`);
        }
        // Include a short stderr tail so the failure cause is in the result log.
        const stderrTail = bambuStderr.trim().split('\n').slice(-8).join('\n');
        if (stderrTail) reasons.push(`stderr tail:\n${stderrTail}`);

        bambuError = new Error(reasons.join('\n'));
        logWarn('Bambu slicing attempt failed', { attempt: bambuAttempt, maxBambuAttempts, durationSeconds: sliceDurationSeconds, timedOut, printOk });

        if (bambuAttempt < maxBambuAttempts) {
          logWarn(`Retrying Bambu slice (attempt ${bambuAttempt + 1}/${maxBambuAttempts}) after ${bambuRetryDelayMs}ms`);
          await new Promise((r) => setTimeout(r, bambuRetryDelayMs));
          continue;
        }
        break;
      }

      logInfo(`Bambu slicer completed in ${sliceDurationSeconds.toFixed(1)}s${bambuAttempt > 1 ? ` (attempt ${bambuAttempt}/${maxBambuAttempts})` : ''}`);
      break;
    }

    if (bambuError) {
      throw bambuError;
    }
  }

  return { geometryPath, printPath: fs.existsSync(printPath) ? printPath : undefined, sliceDurationSeconds };
}
