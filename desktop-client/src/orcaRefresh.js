'use strict';

const ORCA_PREFIXES = Object.freeze({
  personal: '/agent-workspace-orca',
  shared: '/agent-workspace-orca-shared',
});

function orcaRefreshTarget(workbenchUrl, origin) {
  try {
    const url = new URL(workbenchUrl);
    if (
      url.origin !== origin || url.pathname !== '/agent-bridge/workspace/live' ||
      url.username || url.password || url.hash ||
      url.searchParams.getAll('agent').join(',') !== 'orca' ||
      url.searchParams.getAll('mode').join(',') !== 'web'
    ) return null;

    const scope = url.searchParams.getAll('scope').join(',');
    if (scope !== 'personal' && scope !== 'shared') return null;
    const prefix = ORCA_PREFIXES[scope];
    return {
      scope,
      workbenchUrl: url.href,
      documentUrl: new URL(prefix + '/web-index.html', origin).href,
      socketUrl: new URL(prefix + '/ws', origin).href.replace(/^http/, 'ws'),
    };
  } catch {
    return null;
  }
}

/** 仅在指定 Orca 子帧中执行固定检查。配对记录和设备凭据始终留在页面分区。 */
async function reloadPairedOrcaDocument({ workbenchUrl, documentUrl, socketUrl }) {
  const isCurrentDocument = () => window.location.href === documentUrl &&
    window.parent.location.href === workbenchUrl;
  try {
    if (!isCurrentDocument() || window.__ORCA_WEB_CLIENT__ !== true) return false;
    const storageKey = 'orca.web.runtimeEnvironment.v1';
    const saved = window.localStorage.getItem(storageKey);
    const environment = JSON.parse(saved);
    const endpoint = environment?.endpoints?.find(item => item.id === environment.preferredEndpointId);
    if (
      endpoint?.endpoint !== socketUrl || !environment.id || !environment.pairedDeviceId ||
      typeof endpoint.publicKeyB64 !== 'string' ||
      endpoint.deviceToken !== `migrated:${environment.pairedDeviceId}`
    ) return false;

    const database = await new Promise((resolve, reject) => {
      const request = window.indexedDB.open('orca-web-device-keys');
      request.onupgradeneeded = () => request.transaction.abort();
      request.onerror = () => reject(request.error);
      request.onsuccess = () => resolve(request.result);
    });
    let device;
    try {
      device = await new Promise((resolve, reject) => {
        const request = database.transaction('keys', 'readonly').objectStore('keys')
          .get(`${endpoint.publicKeyB64}|${environment.id}`);
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
    } finally {
      database.close();
    }
    if (
      device?.state !== 'active' || device.deviceId !== environment.pairedDeviceId || !device.privateKey ||
      !isCurrentDocument() || window.localStorage.getItem(storageKey) !== saved
    ) return false;

    // 先把结果交回 Electron，再重载该文档，避免销毁执行上下文导致外层误重载。
    window.setTimeout(() => {
      if (isCurrentDocument() && window.localStorage.getItem(storageKey) === saved) window.location.reload();
    }, 0);
    return true;
  } catch {
    return false;
  }
}

async function refreshPairedOrca(webContents, target) {
  const frames = webContents.mainFrame.frames.filter(frame => frame.url === target.documentUrl);
  if (frames.length !== 1) return false;
  return await frames[0].executeJavaScript(
    `(${reloadPairedOrcaDocument.toString()})(${JSON.stringify(target)})`,
  ) === true;
}

module.exports = { orcaRefreshTarget, refreshPairedOrca };
