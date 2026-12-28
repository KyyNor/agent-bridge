'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { test } = require('node:test');

const { restartClient } = require('../src/restart');

test('portable recheck starts the outer EXE before exiting the extracted runtime', async () => {
  const calls = [];
  const app = { isPackaged: true, exit: (code) => calls.push(['exit', code]) };
  const child = new EventEmitter();
  child.unref = () => calls.push(['unref']);
  const launcher = 'C:\\App Downloads\\Renamed Bridge.exe';
  const pending = restartClient(app, {
    platform: 'win32',
    launcher,
    spawnProcess(file, args, options) {
      calls.push(['spawn', file, args, options]);
      return child;
    },
  });
  assert.deepEqual(calls, [['spawn', launcher, [], {
    cwd: 'C:\\App Downloads', detached: true, stdio: 'ignore',
  }]]);
  child.emit('spawn');
  await pending;
  assert.deepEqual(calls.slice(1), [['unref'], ['exit', 0]]);
});

test('portable recheck keeps the current window when the launcher cannot start', async () => {
  const app = { isPackaged: true, exit: () => assert.fail('must stay open') };
  await assert.rejects(restartClient(app, { platform: 'win32', launcher: '' }), /Missing portable launcher/);

  const child = new EventEmitter();
  const pending = restartClient(app, {
    platform: 'win32',
    launcher: 'C:\\Downloads\\AgentBridgeClient.exe',
    spawnProcess: () => child,
  });
  child.emit('error', new Error('file moved'));
  await assert.rejects(pending, /file moved/);
});

test('development recheck uses the Electron relaunch path', async () => {
  const calls = [];
  await restartClient({
    isPackaged: false,
    relaunch: () => calls.push('relaunch'),
    exit: (code) => calls.push(code),
  }, {
    platform: 'win32',
    launcher: 'C:\\Downloads\\AgentBridgeClient.exe',
    spawnProcess: () => assert.fail('development must ignore the portable launcher'),
  });
  assert.deepEqual(calls, ['relaunch', 0]);
});
