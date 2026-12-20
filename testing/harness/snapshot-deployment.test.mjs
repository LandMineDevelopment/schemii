import test from 'node:test';
import assert from 'node:assert/strict';
import childProcess, { spawnSync } from 'node:child_process';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import https from 'node:https';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  assertMatchingDeployment, CANONICAL_LOCAL_ORIGIN, CANONICAL_PREVIEW_ORIGIN, startDeployment,
} from './deployment.mjs';
import { readJSON, writeJSON } from './store.mjs';

const cli = fileURLToPath(new URL('./cli.mjs', import.meta.url));
const flag = '--sqlite-snapshots';
const writableFlag = '--sqlite-writable';
function invoke(...args) {
  return spawnSync(process.execPath, [cli, ...args], { encoding: 'utf8' });
}

function plan(...args) {
  const result = invoke('plan', ...args);
  assert.equal(result.status, 0, result.stderr);
  return JSON.parse(result.stdout);
}

test('SQLite snapshots are an explicit, value-free selection for plan, doctor and prepare only', () => {
  const ordinary = plan();
  const optedIn = plan(flag);
  assert.equal(ordinary.sqliteSnapshots, false);
  assert.deepEqual(optedIn, { ...ordinary, sqliteSnapshots: true });

  // Help still parses all options, without reading credentials or starting a run.
  for (const command of ['doctor', 'prepare']) {
    const result = invoke(command, flag, '--help');
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /--sqlite-snapshots/);
  }
  for (const args of [
    ['plan', flag, flag], ['plan', flag, 'false'], ['plan', flag + '=true'],
    ['prepare', '--launcher-args', flag], ['prepare', '--snapshot-add', 'file'],
    ['setup', flag], ['run', flag], ['resume', flag], ['cleanup', flag],
  ]) {
    const result = invoke(...args, '--help');
    assert.equal(result.status, 2, args.join(' '));
    assert.match(result.stderr, /Invalid or repeated option/);
  }
});

// Exercise the real spawn arguments, receipt writes and reuse decision without
// touching Git, lease descriptors, the launcher, or either HTTPS endpoint.
async function deploymentFixture(t) {
  const root = await mkdtemp(join(tmpdir(), 'snapshot-deployment-'));
  const ledger = join(root, 'qa-deployment.json');
  const launches = [], requests = [];
  const { SCHEMII_QA_LEASE_MODE, SCHEMII_QA_LEASE_FD } = process.env;
  t.after(async () => {
    t.mock.restoreAll();
    syncBuiltinESMExports();
    for (const [key, value] of Object.entries({ SCHEMII_QA_LEASE_MODE, SCHEMII_QA_LEASE_FD })) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    await rm(root, { recursive: true, force: true });
  });
  t.mock.method(fs, 'readlinkSync', path => {
    if (path === '/proc/self/fd/3') return join(root, 'qa-deployment.lock');
    if (path === '/proc/self/fd/4') return join(root, 'qa-startup.lock');
    assert.fail(path);
  });
  t.mock.method(fs, 'closeSync', fd => assert.equal(fd, 4));
  t.mock.method(childProcess, 'execFileSync', (command, args) => {
    if (command === 'flock') return;
    assert.equal(command, 'git');
    assert.equal(args[1], root);
    if (args[2] === 'rev-parse') return args.at(-1) === 'HEAD' ? 'a'.repeat(40) : root;
    assert.ok(['ls-files', 'status'].includes(args[2]));
    return '';
  });
  t.mock.method(childProcess, 'spawn', (command, args, options) => {
    launches.push([command, args]);
    assert.equal(options.cwd, root);
    assert.deepEqual(options.stdio.slice(-2), [3, 4]);
    const child = new EventEmitter();
    queueMicrotask(() => child.emit('close', 0, null));
    return child;
  });
  t.mock.method(https, 'get', (url, options, respond) => {
    requests.push([url.href, options.rejectUnauthorized]);
    respond({ statusCode: 200, resume() {} });
    return new EventEmitter();
  });
  syncBuiltinESMExports();
  process.env.SCHEMII_QA_LEASE_FD = '3';
  const start = (mode, sqliteSnapshots, sqliteWritable) => {
    process.env.SCHEMII_QA_LEASE_MODE = mode;
    return startDeployment({ root, runDir: join(root, mode), sqliteSnapshots, sqliteWritable });
  };
  return { start, launches, requests, root, ledger };
}

for (const enabled of [false, true]) {
  test(`snapshot mode ${enabled} survives resume and permits only same-mode, same-source sharing`, async t => {
    const selection = enabled ? plan(flag) : plan();
    const { start, launches, requests, root, ledger } = await deploymentFixture(t);
    const initial = await start('exclusive', selection.sqliteSnapshots);
    assert.deepEqual(launches, [['./start.sh', enabled ? [flag] : []]]);
    assert.equal(initial.identity.sqliteSnapshots, enabled);
    assert.deepEqual(await readJSON(ledger), initial);
    assert.deepEqual(await readJSON(join(root, 'exclusive', 'deployment.json')), initial);

    const manifest = join(root, 'manifest.json');
    await writeJSON(manifest, { ...selection, deployment: initial });
    const saved = await readJSON(manifest);
    const { identity } = saved.deployment;
    assertMatchingDeployment(identity, initial.identity, saved.sqliteSnapshots);
    assert.throws(() => assertMatchingDeployment(identity, initial.identity, !enabled), /snapshot mode/);
    const resumed = await start('exclusive', saved.sqliteSnapshots);
    assert.deepEqual(resumed.identity, identity);
    assert.deepEqual(launches, [['./start.sh', enabled ? [flag] : []], ['./start.sh', enabled ? [flag] : []]]);
    const shared = await start('shared', saved.sqliteSnapshots);
    assert.equal(shared.reused, true);
    assert.deepEqual(shared.identity, identity);
    assert.deepEqual(await readJSON(join(root, 'shared', 'deployment.json')), shared);
    assert.deepEqual(await readJSON(ledger), resumed);

    await assert.rejects(start('shared', !enabled), /snapshot mode/);
    for (const key of ['commit', 'fingerprint']) {
      await writeJSON(ledger, { identity: { ...identity, [key]: 'different' } });
      await assert.rejects(start('shared', enabled), /source differs/);
    }
    assert.equal(launches.length, 2);
    const checks = [
      [CANONICAL_LOCAL_ORIGIN + '/', false], [CANONICAL_LOCAL_ORIGIN + '/api-map', false],
      [CANONICAL_PREVIEW_ORIGIN + '/', true], [CANONICAL_PREVIEW_ORIGIN + '/api-map', true],
    ];
    assert.deepEqual(requests, [...checks, ...checks, ...checks]);
  });
}

test('omitted snapshot mode means disabled, malformed modes cannot enable or share a deployment', async t => {
  const { start, launches, ledger } = await deploymentFixture(t);
  const { identity } = await start('exclusive');
  assert.equal(identity.sqliteSnapshots, false);
  delete identity.sqliteSnapshots;
  await writeJSON(ledger, { identity });
  assert.equal((await start('shared')).identity.sqliteSnapshots, false);
  await assert.rejects(start('shared', true), /snapshot mode/);
  for (const invalid of ['true', 1, null]) {
    await assert.rejects(start('exclusive', invalid), /boolean/);
    await writeJSON(ledger, { identity: { ...identity, sqliteSnapshots: invalid } });
    await assert.rejects(start('shared', false), /snapshot mode/);
  }
  assert.deepEqual(launches, [['./start.sh', []]]);
});

test('writable SQLite is a separate opt-in at preparation only', () => {
  const ordinary = plan();
  assert.equal(ordinary.sqliteWritable, false);
  assert.deepEqual(plan(writableFlag), { ...ordinary, sqliteWritable: true });
  assert.deepEqual(plan(writableFlag, flag), { ...ordinary, sqliteWritable: true, sqliteSnapshots: true });
  for (const command of ['doctor', 'prepare']) {
    const result = invoke(command, flag, writableFlag, '--help');
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /--sqlite-writable/);
  }
  for (const args of [
    ['plan', writableFlag, writableFlag], ['plan', writableFlag, 'false'],
    ['plan', writableFlag + '=true'], ['prepare', '--writable-add', 'file'],
    ['run', writableFlag], ['resume', writableFlag], ['cleanup', writableFlag],
  ]) {
    assert.equal(invoke(...args, '--help').status, 2, args.join(' '));
  }
});

for (const snapshots of [false, true]) {
  test(`writable mode with snapshots ${snapshots} is pinned on launch, resume and sharing`, async t => {
    const { start, launches, ledger } = await deploymentFixture(t);
    const flags = snapshots ? [flag, writableFlag] : [writableFlag];
    const selection = plan(...flags);
    const { identity } = await start('exclusive', selection.sqliteSnapshots, selection.sqliteWritable);
    assert.equal(identity.sqliteWritable, true);
    assert.equal(identity.sqliteSnapshots, snapshots);
    assert.deepEqual((await readJSON(ledger)).identity, identity);
    assertMatchingDeployment(identity, identity, snapshots, true);
    assert.throws(() => assertMatchingDeployment(identity, identity, snapshots), /writable mode/);
    assert.equal((await start('shared', snapshots, true)).reused, true);
    await assert.rejects(start('shared', snapshots), /writable mode/);
    await assert.rejects(start('shared', !snapshots, true), /snapshot mode/);
    assert.deepEqual(launches, [['./start.sh', flags]]);
  });
}

test('pre-writable receipts only allow a disabled mount, invalid modes cannot start or share', async t => {
  const { start, launches, ledger } = await deploymentFixture(t);
  const { identity } = await start('exclusive', true);
  assert.equal(identity.sqliteWritable, false);
  delete identity.sqliteWritable;
  await writeJSON(ledger, { identity });
  assert.equal((await start('shared', true)).identity.sqliteWritable, false);
  await assert.rejects(start('shared', true, true), /writable mode/);
  for (const invalid of [null, 1, 'true']) {
    await assert.rejects(start('exclusive', true, invalid), /boolean/);
    await writeJSON(ledger, { identity: { ...identity, sqliteWritable: invalid } });
    await assert.rejects(start('shared', true, false), /writable mode/);
  }
  assert.deepEqual(launches, [['./start.sh', [flag]]]);
});
