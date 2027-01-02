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

function buildKettuLiveUrl(origin, scope) {
  const params = new URLSearchParams({ agent: 'kettu', scope, mode: 'web' });
  return `${origin}/agent-bridge/workspace/live?${params.toString()}`;
}

/**
 * 识别 Kettu 目标 URL 并解析为顶层加载信息。
 *
 * - `/agent-bridge/workspace/live?agent=kettu&scope=...&mode=web`（或无 mode）
 *   以顶层 WebContentsView 直接在该分区的 `documentUrl` 加载 `/agent-workspace-kettu[-shared]/`，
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
    const prefix = kettuPrefixFor(scope);
    return {
      scope,
      partition: kettuPartitionFor(scope),
      prefix,
      logicalUrl: url.href,
      documentUrl: new URL(prefix + '/', origin).href,
      header: kettuRouteHeaderFor(scope),
    };
  }
  const scope = kettuScopeFromPath(url.pathname);
  if (!scope) return null;
  return {
    scope,
    partition: kettuPartitionFor(scope),
    prefix: kettuPrefixFor(scope),
    logicalUrl: buildKettuLiveUrl(origin, scope),
    documentUrl: url.href,
    header: kettuRouteHeaderFor(scope),
  };
}

function isWorkbenchLiveUrlForOrigin(rawUrl, origin) {
  try {
    const url = new URL(String(rawUrl || ''));
    return url.origin === origin && url.pathname === '/agent-bridge/workspace/live';
  } catch {
    return false;
  }
}

/**
 * 绑定分区与业务用户：用户变化时清空该分区的 IndexedDB/localStorage/SW/cache，
 * 防止同机换号串用上一个用户的 Kettu hostKey 或会话缓存。
 */
async function syncKettuPartition({ kettuSession, workspaceSession, config, scope, userId, bindings, onBindingsChange }) {
  const previous = bindings && typeof bindings === 'object' ? bindings[scope] : undefined;
  let cleared = false;
  if (previous !== userId) {
    if (kettuSession && typeof kettuSession.clearStorageData === 'function') {
      await kettuSession.clearStorageData({ storages: KETTU_STORAGE_TYPES });
      cleared = true;
    }
    if (bindings && typeof bindings === 'object') {
      bindings[scope] = userId;
    }
    if (typeof onBindingsChange === 'function') {
      await onBindingsChange(bindings);
    }
  }
  await copyOriginCookies(workspaceSession, kettuSession, config.origin);
  return cleared;
}

/** 把默认工作台分区的同源 Cookie（含 SSO 会话）同步到 Kettu 分区。 */
async function copyOriginCookies(sourceSession, targetSession, origin) {
  if (!sourceSession || !targetSession) return 0;
  if (!sourceSession.cookies || !targetSession.cookies) return 0;
  if (typeof sourceSession.cookies.get !== 'function' || typeof targetSession.cookies.set !== 'function') {
    return 0;
  }
  const cookies = await sourceSession.cookies.get({ url: origin });
  let copied = 0;
  for (const cookie of cookies || []) {
    if (!cookie || !cookie.name) continue;
    const payload = {
      url: origin,
      name: cookie.name,
      value: cookie.value,
      path: cookie.path || '/',
      httpOnly: Boolean(cookie.httpOnly),
      secure: Boolean(cookie.secure),
    };
    if (cookie.sameSite) payload.sameSite = cookie.sameSite;
    if (cookie.expirationDate) payload.expirationDate = cookie.expirationDate;
    await targetSession.cookies.set(payload);
    copied += 1;
  }
  return copied;
}

module.exports = {
  WORKSPACE_ROUTE_HEADER,
  KETTU_PARTITIONS,
  KETTU_PREFIXES,
  KETTU_STORAGE_TYPES,
  kettuRouteHeaderFor,
  kettuPartitionFor,
  kettuPrefixFor,
  kettuScopeFromPath,
  buildKettuLiveUrl,
  resolveKettuRoute,
  isWorkbenchLiveUrlForOrigin,
  syncKettuPartition,
  copyOriginCookies,
};
