import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import dotenv from 'dotenv';
import { runRhinoScript, withRhinoSession } from './manager.js';

/** Run a local script through the same instance, locking, and completion path as production. */
async function main(): Promise<void> {
  const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
  dotenv.config({ path: path.join(root, process.platform === 'win32' ? '.env.platform.win' : '.env.platform.mac'), quiet: true });
  dotenv.config({ path: path.join(root, '.env'), override: true, quiet: true });
  const args = process.argv.slice(2);
  const devHarness = args[0] === '--dev-harness';
  if (devHarness) args.shift();
  const script = args.shift();
  if (!script || script === '--help') {
    process.stdout.write('Usage: npm run rhino -- <script.py> [script arguments]\n');
    if (!script) process.exitCode = 1;
    return;
  }
  const cli = process.env.RHINOCODE_CLI;
  if (!cli) throw new Error('RHINOCODE_CLI is not configured');
  const timeoutMs = Number(process.env.TIMEOUT ?? 180) * 1000;
  if (!Number.isFinite(timeoutMs) || timeoutMs <= 0) throw new Error('TIMEOUT must be a positive number of seconds');
  const logger = {
    info: (details: unknown, message?: string) => process.stderr.write(`${message ?? ''} ${JSON.stringify(details)}\n`),
    warn: (details: unknown, message?: string) => process.stderr.write(`${message ?? ''} ${JSON.stringify(details)}\n`),
  };
  await withRhinoSession(cli, async () => {
    for (const directory of ['generators/src/__pycache__', 'generators/dev/_devkit/__pycache__']) {
      fs.rmSync(path.join(root, directory), { recursive: true, force: true });
    }
    const entryScript = devHarness ? path.join(root, 'generators/dev/_devkit/run_harness.py') : script;
    const scriptArgs = devHarness ? [path.resolve(script), ...args] : args;
    const logPath = await runRhinoScript(cli, entryScript, path.join(path.dirname(path.resolve(script)), 'outputs/runs'), {
      timeoutMs, args: scriptArgs, onLog: text => { process.stdout.write(text); },
    }, logger);
    process.stderr.write(`Rhino completed successfully. Log: ${logPath}\n`);
  }, logger);
}

main().catch(error => {
  process.stderr.write(`${error.message}\n`);
  process.exitCode = 1;
});