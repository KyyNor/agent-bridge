'use strict';

/**
 * Kettu 工作台的 Electron 双分区隔离辅助。
 *
 * 官方原版 Kettu 使用根路径与同源 IndexedDB（`kettu.device['this']`）及根作用域
 * Service Worker，个人/共享实例不能共用同一个 Chromium Session。隔离客户端为
 * Kettu 分配两个独立持久分区，并在每个 HTTP / WebSocket 请求上注入确定性路由头
 * `X-AgentBridge-Workspace-Route: kettu:<scope>`；默认工作台分区绝不发送该头。
 * 路由头仅做分流，授权仍由服务端按 SSO、组归属与能力平面重新校验。
 */

const WORKSPACE_ROUTE_HEADER = 'X-AgentBridge-Workspace-Route';
const KETTU_SSO_COOKIE_NAME = 'agent_bridge_sso';

// 同步撤销旧一代的请求权限，覆盖异步 Cookie 操作以及已经开始的沙箱请求。
const partitionEpochs = new WeakMap();
function setPartitionEnabled(session, enabled) {
  partitionEpochs.set(session, { enabled });
}

function sendKettuHeaders(session, config, details, headers, callback) {
  const epoch = partitionEpochs.get(session);
  if (epoch && !epoch.enabled) return callback({ cancel: true });
  const send = () => callback({ requestHeaders: headers });
  const names = Object.keys(headers);
  const origin = headers[names.find(key => key.toLowerCase() === 'origin')];
  if (names.some(key => key.toLowerCase() === 'cookie') ||
      !(origin === 'null' || (details.resourceType === 'subFrame' && !origin))) return send();
  let url;
  try {
    url = new URL(details.url);
  } catch {
    return callback({ cancel: true });
  }
  if (url.origin !== config.origin || url.username || url.password ||
      !/^\/frame\/[A-Za-z0-9_-]{43}\//.test(url.pathname)) return send();
  // 沙箱使用不透明源，Chromium 的默认 fetch 不附带 Cookie。仅主进程补发本分区 SSO。
  session.cookies.get({ url: url.href, name: KETTU_SSO_COOKIE_NAME }).then(cookies => {
    if (epoch !== partitionEpochs.get(session)) return callback({ cancel: true });
    const matches = cookies.filter(c => c.name === KETTU_SSO_COOKIE_NAME && c.value);
    if (matches.length !== 1) return callback({ cancel: true });
    headers.Cookie = KETTU_SSO_COOKIE_NAME + '=' + matches[0].value;
    send();
  }, () => callback({ cancel: true }));
}

const KETTU_PARTITIONS = Object.freeze({
  personal: 'persist:agent-bridge-kettu-personal',
  shared: 'persist:agent-bridge-kettu-shared',
});

const KETTU_PREFIXES = Object.freeze({
  personal: '/agent-workspace-kettu',
  shared: '/agent-workspace-kettu-shared',
});

const KETTU_STORAGE_TYPES = ['indexdb', 'localstorage', 'serviceworkers', 'cachestorage'];

function kettuRouteHeaderFor(scope) {
  if (scope !== 'personal' && scope !== 'shared') return {};
  return { [WORKSPACE_ROUTE_HEADER]: `kettu:${scope}` };
}

function kettuPartitionFor(scope) {
  return scope === 'shared' ? KETTU_PARTITIONS.shared : KETTU_PARTITIONS.personal;
}

function kettuPrefixFor(scope) {
  return scope === 'shared' ? KETTU_PREFIXES.shared : KETTU_PREFIXES.personal;
}

function kettuScopeFromPath(pathname) {
  const path = String(pathname || '');
  for (const scope of ['shared', 'personal']) {
    const prefix = KETTU_PREFIXES[scope];
    if (path === prefix || path.startsWith(prefix + '/')) return scope;
  }
  return null;
}

function buildKettuLiveUrl(origin, scope, profileKey = '') {
  const params = new URLSearchParams({ agent: 'kettu', scope, mode: 'web' });
  const profile = String(profileKey || '').trim();
  if (profile) params.set('profile', profile);
  return `${origin}/agent-bridge/workspace/live?${params.toString()}`;
}

/**
 * 识别 Kettu 目标 URL 并解析为顶层加载信息。
 *
 * - `/agent-bridge/workspace/live?agent=kettu&scope=...&mode=web&profile=...`
 *   以顶层 WebContentsView 直接在该分区的 `documentUrl`（前缀根引导页）加载，
 *   不套 iframe（上游带 `X-Frame-Options: DENY`）；持久化仍保留逻辑 live URL；
 * - 直接访问 `/agent-workspace-kettu[-shared]/...` 时同样归入对应分区并映射回逻辑 live URL。
 */
function resolveKettuRoute(rawUrl, origin) {
  let url;
  try {
    url = new URL(String(rawUrl || ''));
  } catch {
    return null;
  }
  if (url.origin !== origin || url.username || url.password) return null;
  if (url.pathname === '/agent-bridge/workspace/live') {
    if (url.searchParams.getAll('agent').join(',') !== 'kettu') return null;
    const scope = url.searchParams.getAll('scope').join(',');
    if (scope !== 'personal' && scope !== 'shared') return null;
    const mode = url.searchParams.getAll('mode').join(',');
    if (mode && mode !== 'web') return null;
    if (url.searchParams.getAll('profile').length > 1) return null;
    const profileKey = String(url.searchParams.get('profile') || '').trim();
    const prefix = kettuPrefixFor(scope);
    return {
      scope,
      profileKey,
      partition: kettuPartitionFor(scope),
      prefix,
      logicalUrl: buildKettuLiveUrl(origin, scope, profileKey),
      documentUrl: new URL(prefix + '/', origin).href,
      entryUrl: new URL(prefix + '/', origin).href,
      isWorkspaceLive: true,
      header: kettuRouteHeaderFor(scope),
    };
  }
  const scope = kettuScopeFromPath(url.pathname);
  if (!scope) return null;
  const profileKey = String(url.searchParams.get('profile') || '').trim();
  return {
    scope,
    profileKey,
    partition: kettuPartitionFor(scope),
    prefix: kettuPrefixFor(scope),
    logicalUrl: buildKettuLiveUrl(origin, scope, profileKey),
    documentUrl: url.href,
    entryUrl: new URL(kettuPrefixFor(scope) + '/', origin).href,
    isWorkspaceLive: false,
    header: kettuRouteHeaderFor(scope),
  };
}

async function clearOriginCookies(session, origin) {
  if (!session || !session.cookies || !origin) return 0;
  if (typeof session.cookies.get !== 'function' || typeof session.cookies.remove !== 'function') {
    return 0;
  }
  let removed = 0;
  const cookies = await session.cookies.get({});
  for (const cookie of cookies || []) {
    if (!cookie || !cookie.name) continue;
    await session.cookies.remove(new URL(cookie.path || '/', origin).href, cookie.name);
    removed += 1;
  }
  return removed;
}

/**
 * 清空指定 Kettu 分区的页面存储、HTTP 缓存与认证 Cookie。
 * 换号时与同步前都必须执行，避免旧用户 Cookie/缓存/Service Worker 残留。
 */
async function clearKettuPartitionData(session, origin) {
  if (!session) return false;
  const actions = [clearOriginCookies(session, origin)];
  if (session.clearStorageData) actions.push(session.clearStorageData({ storages: KETTU_STORAGE_TYPES }));
  if (session.clearCache) actions.push(session.clearCache());
  if (session.clearAuthCache) actions.push(session.clearAuthCache().catch(() => {}));
  const results = await Promise.allSettled(actions);
  const failed = results.find(result => result.status === 'rejected');
  if (failed) throw failed.reason;
  return Boolean(session.clearStorageData || session.clearCache);
}

/**
 * 把默认工作台分区的 Web SSO Cookie 单向同步到 Kettu 分区。
 *
 * 同步前先清理目标分区全部旧 Cookie（绝不把维护管理员 Cookie 或任何其他平台
 * Cookie 复制进 Kettu 分区），只复制必要的 ``agent_bridge_sso``。
 */
async function copyOriginCookies(sourceSession, targetSession, origin, options = {}) {
  if (!sourceSession || !targetSession) return 0;
  if (!sourceSession.cookies || !targetSession.cookies) return 0;
  if (typeof sourceSession.cookies.get !== 'function' || typeof targetSession.cookies.set !== 'function') {
    return 0;
  }
  const ssoCookieName = String(options.ssoCookieName || KETTU_SSO_COOKIE_NAME);
  if (options.clearExisting !== false) {
    await clearOriginCookies(targetSession, origin);
  }
  const cookies = await sourceSession.cookies.get({ url: origin });
  const sso = (cookies || []).find((cookie) => cookie && cookie.name === ssoCookieName);
  if (!sso) return 0;
  if (options.expectedToken && options.expectedToken !== sso.value) throw new Error('登录状态已经变化');
  const payload = {
    url: origin,
    name: sso.name,
    value: sso.value,
    path: sso.path || '/',
    httpOnly: Boolean(sso.httpOnly),
    secure: Boolean(sso.secure),
  };
  if (sso.sameSite) payload.sameSite = sso.sameSite;
  if (sso.expirationDate) payload.expirationDate = sso.expirationDate;
  await targetSession.cookies.set(payload);
  return 1;
}

/**
 * 绑定分区与业务用户：用户变化时清空该分区的存储/缓存/旧 Cookie 并重同步 SSO；
 * 只有绑定记录成功持久化且 SSO Cookie 已同步后才返回供页面加载。
 */
async function syncKettuPartition({
  kettuSession,
  workspaceSession,
  config,
  scope,
  userId,
  bindings,
  onBindingsChange,
  ssoCookieName = KETTU_SSO_COOKIE_NAME,
  expectedToken,
}) {
  if (!kettuSession || !workspaceSession || !config || !config.origin) {
    throw new Error('Kettu 分区会话不可用');
  }
  if (!userId) throw new Error('未识别到当前登录用户，请重新登录');
  const previous = bindings && typeof bindings === 'object' ? bindings[scope] : undefined;
  const userChanged = previous !== userId;
  const origin = config.origin;
  if (userChanged) {
    await clearKettuPartitionData(kettuSession, origin);
  } else {
    // 即使同一用户，也在同步前清除目标分区旧认证 Cookie，避免残留管理员/旧令牌。
    await clearOriginCookies(kettuSession, origin);
  }
  const copied = await copyOriginCookies(workspaceSession, kettuSession, origin, {
    ssoCookieName,
    expectedToken,
    clearExisting: false,
  });
  if (!copied) {
    throw new Error('未找到有效的统一登录会话，请重新登录 Agent Bridge');
  }
  if (userChanged && bindings && typeof bindings === 'object') {
    const hadPrevious = Object.prototype.hasOwnProperty.call(bindings, scope);
    bindings[scope] = userId;
    if (typeof onBindingsChange === 'function') {
      let persisted;
      try {
        persisted = await onBindingsChange(bindings);
      } catch (error) {
        if (hadPrevious) bindings[scope] = previous;
        else delete bindings[scope];
        await clearOriginCookies(kettuSession, origin);
        throw error;
      }
      if (persisted === false) {
        if (hadPrevious) bindings[scope] = previous;
        else delete bindings[scope];
        await clearOriginCookies(kettuSession, origin);
        throw new Error('无法保存 Kettu 分区绑定记录');
      }
    }
  }
  return userChanged;
}

/**
 * 调用服务端工作台授权接口绑定范围与能力平面并启动/复用 Kettu runtime。
 * 不得跳过此步直接加载内页（否则会使用旧 Profile 或未启动实例）。
 */
async function authorizeKettuWorkspace({ workspaceSession, config, scope, profileKey, userAgent = '' }) {
  if (!workspaceSession || typeof workspaceSession.fetch !== 'function') {
    throw new Error('工作台会话不可用');
  }
  if (!config || !config.origin) throw new Error('Kettu 工作台配置无效');
  const url =
    `${config.origin}/api/v1/agent-workspace/authorize` +
    `?agent=kettu&mode=web`;
  const headers = { 'Content-Type': 'application/json', Accept: 'application/json' };
  if (userAgent) headers['User-Agent'] = userAgent;
  const response = await workspaceSession.fetch(url, {
    method: 'POST',
    credentials: 'include',
    cache: 'no-store',
    redirect: 'error',
    headers,
    body: JSON.stringify({ scope, profile_key: profileKey || null }),
    signal: AbortSignal.timeout(90000),
  });
  let payload = null;
  try {
    payload = typeof response.json === 'function' ? await response.json() : null;
  } catch {
    payload = null;
  }
  if (!response.ok) {
    const detail =
      payload && typeof payload.detail === 'string' && payload.detail
        ? payload.detail
        : response.status === 401 || response.status === 403
          ? '当前账号无权进入 Kettu 工作台，请重新登录或联系管理员。'
          : 'Kettu 工作台授权失败，请稍后重试。';
    const error = new Error(detail);
    error.status = response.status;
    throw error;
  }
  return payload || {};
}

module.exports = {
  sendKettuHeaders, setPartitionEnabled,
  WORKSPACE_ROUTE_HEADER,
  KETTU_SSO_COOKIE_NAME,
  KETTU_PARTITIONS,
  KETTU_PREFIXES,
  KETTU_STORAGE_TYPES,
  kettuRouteHeaderFor,
  kettuPartitionFor,
  kettuPrefixFor,
  kettuScopeFromPath,
  buildKettuLiveUrl,
  resolveKettuRoute,
  clearOriginCookies,
  clearKettuPartitionData,
  syncKettuPartition,
  copyOriginCookies,
  authorizeKettuWorkspace,
};
