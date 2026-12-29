'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const { createTabManager } = require('../src/tabManager');

const origin = 'http://127.0.0.1:18765';
const workbenchUrl = (agent, scope) => origin + `/agent-bridge/workspace/live?agent=${agent}&scope=${scope}&mode=web`;
const prefix = scope => '/agent-workspace-orca' + (scope === 'shared' ? '-shared' : '');

function setup({ scope = 'personal', agent = 'orca', status = 'valid', frameScope = scope,
  endpointScope = scope, frameSuffix = '', activeDevice = true, access = 'allowed' } = {}) {
  const calls = [];
  const url = workbenchUrl(agent, scope);
  const frameUrl = origin + prefix(frameScope) + '/web-index.html' + frameSuffix;
  const window = {
    location: { href: frameUrl, reload: () => calls.push('child') },
    parent: { location: { href: url } },
    __ORCA_WEB_CLIENT__: true,
    localStorage: {
      getItem: () => JSON.stringify({
        id: 'environment', preferredEndpointId: 'primary', pairedDeviceId: 'test-device',
        endpoints: [{
          id: 'primary', endpoint: origin.replace('http:', 'ws:') + prefix(endpointScope) + '/ws',
          deviceToken: 'migrated:test-device', publicKeyB64: 'test-key',
        }],
      }),
    },
    indexedDB: {
      open() {
        const request = {};
        queueMicrotask(() => {
          request.result = {
            transaction(store, mode) {
              assert.equal(store, 'keys');
              assert.equal(mode, 'readonly');
              return { objectStore: () => ({
                get(id) {
                  assert.equal(id, 'test-key|environment');
                  const lookup = {};
                  queueMicrotask(() => {
                    lookup.result = activeDevice
                      ? { state: 'active', deviceId: 'test-device', privateKey: {} }
                      : undefined;
                    lookup.onsuccess();
                  });
                  return lookup;
                },
              }) };
            },
            close() {},
          };
          request.onsuccess();
        });
        return request;
      },
    },
    setTimeout: callback => callback(),
  };
  const webContents = {
    getURL: () => url,
    mainFrame: { frames: [{
      url: frameUrl,
      executeJavaScript(script) {
        calls.push('inspect');
        return vm.runInNewContext(script, { window, JSON });
      },
    }] },
    reload: () => calls.push('outer'),
  };
  const tabs = createTabManager({
    config: { origin },
    getShellWindow: () => null,
    onStateChange: () => {},
    async checkSession() {
      calls.push('me');
      return status;
    },
    async checkOrcaRefreshAccess(targetScope) {
      calls.push(`access:${targetScope}`);
      return access;
    },
    onRefreshDenied: result => calls.push(result),
  });
  tabs.tabs.push({ id: 1, webRtcGuardInstalled: true, guard: { isAttached: () => true }, view: { webContents } });
  tabs.activateTab(1);
  return { calls, reload: tabs.reloadActive };
}

for (const scope of ['personal', 'shared']) {
  test(`已配对 Orca 在校验登录后只重载当前 ${scope} 子帧`, async () => {
    const { calls, reload } = setup({ scope });
    await reload();
    assert.deepEqual(calls, ['me', `access:${scope}`, 'inspect', 'child']);
  });
}

for (const status of ['expired', 'unavailable']) {
  test(`平台会话 ${status} 时走原工作台入口，不检查或重载 Orca 子帧`, async () => {
    const { calls, reload } = setup({ status });
    await reload();
    assert.deepEqual(calls, ['me', 'outer']);
  });
}

test('不在其他范围的文档或带配对片段的文档中执行重载检查', async () => {
  for (const options of [{ frameScope: 'shared' }, { frameSuffix: '#pairing=' }]) {
    const { calls, reload } = setup(options);
    await reload();
    assert.deepEqual(calls, ['me', 'access:personal', 'outer']);
  }
});

test('保存的端点属于其他范围或没有有效设备时走原工作台入口', async () => {
  for (const options of [{ endpointScope: 'shared' }, { activeDevice: false }]) {
    const { calls, reload } = setup(options);
    await reload();
    assert.deepEqual(calls, ['me', 'access:personal', 'inspect', 'outer']);
  }
});

test('DSH、DSH Bots 和 Pi 直接走原有刷新', async () => {
  for (const agent of ['dsh', 'dshbot', 'pi']) {
    const { calls, reload } = setup({ agent });
    await reload();
    assert.deepEqual(calls, ['outer']);
  }
});


test('目标授权被拒绝或无法确认时既不重载内页，也不回放启动配对', async () => {
  for (const access of ['denied', 'unavailable']) {
    const { calls, reload } = setup({ scope: 'shared', access });
    await reload();
    assert.deepEqual(calls, ['me', 'access:shared', access]);
  }
});

test('无现役工作台时保留正常进入流程', async () => {
  const { calls, reload } = setup({ access: 'reenter' });
  await reload();
  assert.deepEqual(calls, ['me', 'access:personal', 'outer']);
});
