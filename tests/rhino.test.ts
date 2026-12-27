import assert from 'node:assert/strict';
import { fork, spawn } from 'node:child_process';
import { once } from 'node:events';
import fs from 'node:fs';
import path from 'node:path';
import { test } from 'node:test';
import { monitorRhinoRun, RhinoRunError } from '../src/rhino/run-monitor.js';
import { canManageRhinoTarget, markRhinoRunUncertain, parseRhinoTargets, runRhinoOperation, selectRhinoTarget, withRhinoSession } from '../src/rhino/manager.js';
import { geometryDeadlineMs, runPipeline } from '../src/processors/pipeline.js';

test('only Flex 2 batches receive additional geometry time per member', () => {
  const base = 120_000;
  const batch = { splints: Array(18).fill({}) };
  assert.equal(geometryDeadlineMs('InfinityFlex2', JSON.stringify(batch), base), 630_000);
  assert.equal(geometryDeadlineMs('InfinityFlex2', { splints: [{}, {}] }, base), 150_000);
  assert.equal(geometryDeadlineMs('InfinityFlex2', { splints: Array(19).fill({}) }, base), base);
  assert.equal(geometryDeadlineMs('InfinityFlex2', {}, base), base);
  assert.equal(geometryDeadlineMs('InfinityExtend2', batch, base), base);
});

test('discovery validates the real RhinoCode processId schema', () => {
  const targets = parseRhinoTargets('RhinoCode\n[{"pipeId":"pipe-1","processId":123,"processVersion":"8.36"}]');
  assert.equal(selectRhinoTarget(targets)?.processId, 123);
  assert.throws(() => parseRhinoTargets('[{"pipeId":"pipe-1","pid":123}]'), /invalid/);
  assert.equal(selectRhinoTarget([], ''), undefined);
});

test('multiple Rhino instances are never selected implicitly', () => {
  const targets = [{ pipeId: 'one', processId: 1 }, { pipeId: 'two', processId: 2 }];
  assert.throws(() => selectRhinoTarget(targets, ''), /Multiple/);
  assert.equal(selectRhinoTarget(targets, 'two')?.processId, 2);
  assert.throws(() => selectRhinoTarget(targets, 'missing'), /not available/);
});

test('sessions serialize, allow nested calls, and release locks after exceptions', async () => {
  const { directory } = fixture();
  const original = process.env.RHINO_CONTROL_DIR;
  process.env.RHINO_CONTROL_DIR = directory;
  const events: string[] = [];
  try {
    await Promise.all([
      withRhinoSession('test-cli', async () => {
        events.push('first');
        assert.ok(fs.existsSync(path.join(directory, 'rhino-session.lock')));
        await withRhinoSession('test-cli', async () => { events.push('nested'); });
        await new Promise(resolve => setTimeout(resolve, 5));
        events.push('first-done');
      }),
      withRhinoSession('test-cli', async () => { events.push('second'); }),
    ]);
    assert.deepEqual(events, ['first', 'nested', 'first-done', 'second']);
    await assert.rejects(withRhinoSession('test-cli', async () => { throw new Error('test failure'); }), /test failure/);
    assert.equal(fs.existsSync(path.join(directory, 'rhino-session.lock')), false);
    fs.writeFileSync(path.join(directory, 'rhino-session.lock'), 'another process');
    await assert.rejects(withRhinoSession('test-cli', async () => {}), /locked/);
    assert.equal(fs.readFileSync(path.join(directory, 'rhino-session.lock'), 'utf8'), 'another process');
  } finally {
    if (original === undefined) delete process.env.RHINO_CONTROL_DIR;
    else process.env.RHINO_CONTROL_DIR = original;
    fs.rmSync(directory, { recursive: true });
  }
});

test('only recorded targets are owned and uncertain runs retain their safety lock', async () => {
  const { directory } = fixture();
  const original = process.env.RHINO_CONTROL_DIR;
  const adoption = process.env.RHINO_ALLOW_ATTACHED_RESTART;
  process.env.RHINO_CONTROL_DIR = directory;
  delete process.env.RHINO_ALLOW_ATTACHED_RESTART;
  try {
    const target = { pipeId: 'owned', processId: 123 };
    assert.equal(canManageRhinoTarget(target), false);
    fs.writeFileSync(path.join(directory, 'managed-rhino.json'), JSON.stringify(target));
    assert.equal(canManageRhinoTarget(target), true);
    assert.equal(canManageRhinoTarget({ ...target, processId: 456 }), false);
    await withRhinoSession('test-cli', async () => { markRhinoRunUncertain(); });
    assert.equal(JSON.parse(fs.readFileSync(path.join(directory, 'rhino-session.lock'), 'utf8')).status, 'completion-unconfirmed');
    await assert.rejects(withRhinoSession('test-cli', async () => {}), /locked/);
  } finally {
    if (original === undefined) delete process.env.RHINO_CONTROL_DIR;
    else process.env.RHINO_CONTROL_DIR = original;
    if (adoption === undefined) delete process.env.RHINO_ALLOW_ATTACHED_RESTART;
    else process.env.RHINO_ALLOW_ATTACHED_RESTART = adoption;
    fs.rmSync(directory, { recursive: true });
  }
});

test('only one caller can reclaim an interrupted pre-dispatch session', { timeout: 10_000 }, async () => {
  const { directory } = fixture();
  const script = path.join(directory, 'contender.mjs');
  const manager = new URL('../src/rhino/manager.ts', import.meta.url).href;
  fs.writeFileSync(script, `
import { RhinoSessionLockedError, withRhinoSession } from ${JSON.stringify(manager)};
import { once } from 'node:events';
try {
  await withRhinoSession('unused', async () => {
    const release = once(process, 'message');
    process.send('acquired');
    await release;
  });
} catch (error) {
  if (!(error instanceof RhinoSessionLockedError)) throw error;
  process.send('locked');
} finally {
  process.disconnect();
}
`);
  const children: ReturnType<typeof start>[] = [];
  function start() {
    const child = fork(script, { execArgv: ['--import', 'tsx'], env: { ...process.env, RHINO_CONTROL_DIR: directory } });
    const result = new Promise<unknown>((resolve, reject) => {
      child.once('message', resolve);
      child.once('error', reject);
      child.once('exit', (code, signal) => reject(new Error(`Contender exited before responding: ${code ?? signal}`)));
    });
    const done = once(child, 'close');
    return { child, result, done };
  }
  try {
    const owner = start();
    children.push(owner);
    assert.equal(await owner.result, 'acquired');
    const blocked = start();
    children.push(blocked);
    assert.equal(await blocked.result, 'locked');
    await blocked.done;
    owner.child.kill('SIGKILL');
    await owner.done;

    const contenders = [start(), start()];
    children.push(...contenders);
    const results = await Promise.all(contenders.map(contender => contender.result));
    assert.deepEqual([...results].sort(), ['acquired', 'locked']);
    contenders[results.indexOf('acquired')].child.send('release');
    await Promise.all(contenders.map(contender => contender.done));
    assert.equal(fs.existsSync(path.join(directory, 'rhino-session.lock')), false);
  } finally {
    for (const { child } of children) {
      if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
    }
    await Promise.all(children.map(contender => contender.done));
    fs.rmSync(directory, { recursive: true });
  }
});

test('a reused Rhino PID does not block recovery of the previous instance', async () => {
  const { directory } = fixture();
  const original = process.env.RHINO_CONTROL_DIR;
  const lockPath = path.join(directory, 'rhino-session.lock');
  process.env.RHINO_CONTROL_DIR = directory;
  try {
    const record = await withRhinoSession('unused', async () => JSON.parse(fs.readFileSync(lockPath, 'utf8')));
    assert.ok(record.owner.start);
    fs.writeFileSync(lockPath, JSON.stringify({
      ...record,
      targets: [{ pid: process.pid, start: process.platform === 'win32' ? '630822816000000000' : 'Sat Jan  1 00:00:00 2000' }],
      status: 'completion-unconfirmed',
    }));
    assert.equal(await withRhinoSession('unused', async () => 'recovered'), 'recovered');
    assert.equal(fs.existsSync(lockPath), false);
  } finally {
    if (original === undefined) delete process.env.RHINO_CONTROL_DIR; else process.env.RHINO_CONTROL_DIR = original;
    fs.rmSync(directory, { recursive: true });
  }
});

function fixture() {
  const root = path.resolve('.tmp');
  fs.mkdirSync(root, { recursive: true });
  const directory = fs.mkdtempSync(path.join(root, 'rhino-test-'));
  return { directory, logPath: path.join(directory, 'run.log') };
}

test('production Python and GH paths preserve job logs on success and explicit failure', { skip: process.platform === 'win32' }, async () => {
  const { directory } = fixture();
  const originalControl = process.env.RHINO_CONTROL_DIR;
  const originalProbe = process.env.RHINO_EXECUTION_PROBE_ENABLED;
  const originalMode = process.env.RHINO_TEST_MODE;
  process.env.RHINO_CONTROL_DIR = path.join(directory, 'control');
  process.env.RHINO_EXECUTION_PROBE_ENABLED = 'false';
  try {
    const cli = path.join(directory, 'fake-rhinocode.cjs');
    fs.writeFileSync(cli, `#!/usr/bin/env node
const fs = require('node:fs');
const path = require('node:path');
const args = process.argv.slice(2);
if (args[0] === 'list') {
  console.log(JSON.stringify([{pipeId:'test-pipe',processId:123456,processVersion:'8.36'}]));
} else {
  if (args[0] !== '--rhino' || args[1] !== 'test-pipe') process.exit(9);
  const outbox = process.env.SF_OUTBOX_DIR;
  const base = process.env.SF_JOB_BASENAME;
  const failed = process.env.RHINO_TEST_MODE === 'failure';
  fs.writeFileSync(path.join(outbox, base + '.3mf'), Buffer.alloc(1024));
  fs.writeFileSync(path.join(outbox, base + '.meta.json'), '{}');
  fs.writeFileSync(path.join(outbox, 'log.txt'), 'Geometry phase detail\\n' +
    (failed ? 'Traceback: geometry failed\\n[PIPELINE_RESULT:FAILURE]\\n' : '[PIPELINE_RESULT:SUCCESS]\\n'));
}
`, { mode: 0o755 });
    for (const kind of ['py', 'gh']) {
      const generatorDir = path.join(directory, kind);
      fs.mkdirSync(generatorDir);
      fs.writeFileSync(path.join(generatorDir, `Test.${kind}`), 'test fixture');
      for (const mode of ['success', 'failure']) {
        process.env.RHINO_TEST_MODE = mode;
        const outbox = path.join(directory, `${kind}-${mode}`);
        fs.mkdirSync(outbox);
        const messages: string[] = [];
        const operation = runPipeline({
          id: 'test', algorithm: 'Test', baseName: 'Test_test', params: {},
          ghScriptsDir: generatorDir, outboxDir: outbox,
          rhinoCodeCli: cli, rhinoCli: 'must-not-launch', keepRhinoAlive: true,
          jobLog: (_level, message) => { messages.push(message); },
        });
        if (mode === 'failure') await assert.rejects(operation, /Rhino reported failure/);
        else assert.equal((await operation).geometryPath, path.join(outbox, 'Test_test.3mf'));
        assert.ok(messages.some(message => message.includes('RHINO LOG START') && message.includes('Geometry phase detail')));
        if (mode === 'failure') assert.ok(messages.some(message => message.includes('Traceback: geometry failed')));
        assert.equal(fs.existsSync(path.join(process.env.RHINO_CONTROL_DIR, 'rhino-session.lock')), false);
      }
    }
  } finally {
    for (const [key, value] of Object.entries({ RHINO_CONTROL_DIR: originalControl, RHINO_EXECUTION_PROBE_ENABLED: originalProbe, RHINO_TEST_MODE: originalMode })) {
      if (value === undefined) delete process.env[key]; else process.env[key] = value;
    }
    fs.rmSync(directory, { recursive: true });
  }
});

test('geometry alone is not successful completion', async () => {
  const { directory, logPath } = fixture();
  try {
    await assert.rejects(monitorRhinoRun({
      logPath, outputReady: () => true,
      maxTimeoutMs: 200, noProgressTimeoutMs: 20, inactivityTimeoutMs: 100, pollMs: 2,
    }), (error: unknown) => error instanceof RhinoRunError && error.reason === 'no-progress');
  } finally { fs.rmSync(directory, { recursive: true }); }
});

test('a stuck dispatch is bounded by the run deadline and keeps the safety lock', { skip: process.platform === 'win32' }, async () => {
  const { directory, logPath } = fixture();
  const original = process.env.RHINO_CONTROL_DIR;
  process.env.RHINO_CONTROL_DIR = directory;
  const rhino = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)']);
  const rhinoExited = once(rhino, 'close');
  try {
    await once(rhino, 'spawn');
    const cli = path.join(directory, 'hanging-rhinocode.cjs');
    const lockPath = path.join(directory, 'rhino-session.lock');
    fs.writeFileSync(cli, `#!/usr/bin/env node
if (process.argv[2] === 'list') {
  console.log(JSON.stringify([{pipeId:'test-pipe',processId:${rhino.pid}}]));
} else {
  const fs = require('node:fs');
  const lock = JSON.parse(fs.readFileSync(${JSON.stringify(lockPath)}, 'utf8'));
  if (!lock.targets.some(target => target.pid === ${rhino.pid} && target.start)) process.exit(1);
  fs.writeFileSync(${JSON.stringify(logPath)}, 'dispatch recorded before CLI start');
  setInterval(() => {}, 1000);
}
`, { mode: 0o755 });
    await assert.rejects(runRhinoOperation(cli, ['script', 'never-runs.py'], {
      logPath, maxTimeoutMs: 500, noProgressTimeoutMs: 1000, inactivityTimeoutMs: 1000, pollMs: 5,
    }), (error: unknown) => error instanceof RhinoRunError && error.reason === 'max');
    assert.equal(fs.readFileSync(logPath, 'utf8'), 'dispatch recorded before CLI start');
    assert.equal(JSON.parse(fs.readFileSync(lockPath, 'utf8')).status, 'completion-unconfirmed');
    await assert.rejects(withRhinoSession(cli, async () => {}), /may still be running the previous job/);

    rhino.kill();
    await rhinoExited;
    assert.equal(await withRhinoSession(cli, async () => 'recovered'), 'recovered');
    assert.equal(fs.existsSync(lockPath), false);
  } finally {
    if (rhino.exitCode === null && rhino.signalCode === null) rhino.kill();
    await rhinoExited;
    if (original === undefined) delete process.env.RHINO_CONTROL_DIR; else process.env.RHINO_CONTROL_DIR = original;
    fs.rmSync(directory, { recursive: true });
  }
});

test('failure takes precedence over success and existing geometry', async () => {
  const { directory, logPath } = fixture();
  try {
    fs.writeFileSync(logPath, '[PIPELINE_RESULT:SUCCESS]\n[PIPELINE_RESULT:FAILURE] bad geometry\n');
    await assert.rejects(monitorRhinoRun({
      logPath, outputReady: () => true,
      maxTimeoutMs: 200, noProgressTimeoutMs: 100, inactivityTimeoutMs: 100,
    }), (error: unknown) => error instanceof RhinoRunError && error.reason === 'failure');
  } finally { fs.rmSync(directory, { recursive: true }); }
});

test('split markers are recognized and log text is relayed intact', async () => {
  const { directory, logPath } = fixture();
  const messages: string[] = [];
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    fs.writeFileSync(logPath, 'Building mesh\n[PIPELINE_RESULT:SUC');
    timer = setTimeout(() => fs.appendFileSync(logPath, 'CESS]\n'), 10);
    await monitorRhinoRun({
      logPath, onLog: text => messages.push(text),
      maxTimeoutMs: 500, noProgressTimeoutMs: 100, inactivityTimeoutMs: 200, pollMs: 2,
    });
    assert.equal(messages.join(''), 'Building mesh\n[PIPELINE_RESULT:SUCCESS]\n');
  } finally {
    clearTimeout(timer);
    fs.rmSync(directory, { recursive: true });
  }
});

test('success still waits for validated output', async () => {
  const { directory, logPath } = fixture();
  try {
    fs.writeFileSync(logPath, '[PIPELINE_RESULT:SUCCESS]\n');
    await assert.rejects(monitorRhinoRun({
      logPath, outputReady: () => false,
      maxTimeoutMs: 200, noProgressTimeoutMs: 100, inactivityTimeoutMs: 20, pollMs: 2,
    }), (error: unknown) => error instanceof RhinoRunError && error.reason === 'inactivity');
  } finally { fs.rmSync(directory, { recursive: true }); }
});

test('ongoing activity does not bypass the hard deadline', async () => {
  const { directory, logPath } = fixture();
  fs.writeFileSync(logPath, 'started\n');
  const timer = setInterval(() => fs.appendFileSync(logPath, 'working\n'), 4);
  try {
    await assert.rejects(monitorRhinoRun({
      logPath, maxTimeoutMs: 40, noProgressTimeoutMs: 100, inactivityTimeoutMs: 100, pollMs: 2,
    }), (error: unknown) => error instanceof RhinoRunError && error.reason === 'max');
  } finally {
    clearInterval(timer);
    fs.rmSync(directory, { recursive: true });
  }
});

test('truncating a log invalidates any earlier success marker', async () => {
  const { directory, logPath } = fixture();
  let outputReady = false;
  fs.writeFileSync(logPath, '[PIPELINE_RESULT:SUCCESS]\n');
  const timer = setTimeout(() => { fs.writeFileSync(logPath, 'new run\n'); outputReady = true; }, 10);
  try {
    await assert.rejects(monitorRhinoRun({
      logPath, outputReady: () => outputReady,
      maxTimeoutMs: 200, noProgressTimeoutMs: 100, inactivityTimeoutMs: 40, pollMs: 2,
    }), (error: unknown) => error instanceof RhinoRunError && error.reason === 'inactivity');
  } finally {
    clearTimeout(timer);
    fs.rmSync(directory, { recursive: true });
  }
});