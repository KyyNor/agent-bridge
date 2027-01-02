'use strict';

const {
  KETTU_SSO_COOKIE_NAME, authorizeKettuWorkspace, clearKettuPartitionData,
  clearOriginCookies, setPartitionEnabled, syncKettuPartition,
} = require('./kettuPartitions');

/** 两个分区共享账号和绑定文件。换号、同步和授权按顺序执行，Cookie 变更立即中断旧页面。 */
function createKettuAccess({ config, workspaceSession, kettuSessions, tabManager, userAgent, bindings, persist }) {
  const scopes = ['personal', 'shared'];
  let pending = Promise.resolve();
  let generation = 0;
  let currentUser = '';
  let currentToken = '';
  let disposed = false;

  function freeze() {
    for (const scope of scopes) setPartitionEnabled(kettuSessions[scope], false);
  }
  freeze();

  function serialize(action) {
    const task = pending.then(action);
    pending = task.catch(() => {});
    return task;
  }

  async function reset(closeTabs = () => tabManager.closeKettuTabs()) {
    freeze();
    closeTabs();
    currentUser = '';
    currentToken = '';
    for (const scope of scopes) delete bindings[scope];
    const saved = Promise.resolve().then(() => persist(bindings));
    const results = await Promise.allSettled(
      [saved, ...scopes.map(scope => clearKettuPartitionData(kettuSessions[scope], config.origin))],
    );
    const failure = results.find(result => result.status === 'rejected');
    if (failure) throw failure.reason;
    if (results[0].value === false) throw new Error('无法保存 Kettu 分区绑定记录');
  }

  async function readIdentity() {
    const response = await workspaceSession.fetch(config.origin + '/api/v1/agent-workspace/kettu/identity', {
      credentials: 'include', cache: 'no-store', redirect: 'error',
      headers: { 'User-Agent': userAgent }, signal: AbortSignal.timeout(5000),
    });
    if (!response.ok && response.status !== 401 && response.status !== 403) {
      throw new Error('暂时无法确认登录状态');
    }
    const user = response.ok ? (await response.json()).user_id?.trim() : '';
    const cookies = await workspaceSession.cookies.get({ url: config.origin, name: KETTU_SSO_COOKIE_NAME });
    const token = cookies.find(cookie => cookie.name === KETTU_SSO_COOKIE_NAME)?.value;
    return { user, token };
  }

  async function identify(epoch, closeTabs) {
    let identity;
    try {
      identity = await readIdentity();
    } catch (error) {
      if (epoch === generation && !disposed) await reset(closeTabs);
      throw error;
    }
    const { user, token } = identity;
    if (epoch !== generation || disposed) throw new Error('登录状态已经变化');
    if (!user || !token) {
      await reset(closeTabs);
      throw Object.assign(new Error('登录已失效，请重新登录'), { status: 401 });
    }
    if ((currentUser && currentUser !== user) ||
        scopes.some(scope => bindings[scope] && bindings[scope] !== user)) {
      await reset(closeTabs);
    }
    if (epoch !== generation || disposed) throw new Error('登录状态已经变化');
    currentUser = user;
    currentToken = token;
    return user;
  }

  function prepare(route, context = {}, attempts = 0) {
    const epoch = generation;
    return serialize(async () => {
      if (disposed || context.isClosed?.() || epoch !== generation) throw new Error('登录状态已经变化');
      const { scope, profileKey } = route;
      const previousUser = currentUser;
      const userId = await identify(epoch, () => tabManager.closeKettuTabs(context.initializing ? context.tabId : null));
      if (!context.initializing && previousUser && previousUser !== userId) throw new Error('登录状态已经变化');
      const kettuSession = kettuSessions[scope];
      try {
        await syncKettuPartition({
          kettuSession, workspaceSession, config, scope, userId,
          bindings, onBindingsChange: persist, expectedToken: currentToken,
        });
        if (disposed || epoch !== generation) throw new Error('登录状态已经变化');
        setPartitionEnabled(kettuSession, true);
        if (!context.syncOnly) {
          await authorizeKettuWorkspace({ workspaceSession: kettuSession, config, scope, profileKey, userAgent });
        }
        if (disposed || epoch !== generation) throw new Error('登录状态已经变化');
      } catch (error) {
        if (disposed || epoch !== generation || error.status === 401) {
          await clearOriginCookies(kettuSession, config.origin);
          if (epoch === generation) await reset();
          else if (!context.handoff) tabManager.closeTab(context.tabId);
        }
        throw error;
      }
    }).catch(error => {
      // Chromium 的 303 导航和 Cookie 通知来自不同事件队列。仅重试尚未加载文档的直达入口。
      if (context.handoff && !disposed && !context.isClosed?.() && epoch !== generation && attempts < 2) {
        return prepare(route, context, attempts + 1);
      }
      throw error;
    });
  }

  function changed(_event, cookie, cause, removed) {
    if (disposed || cookie.name !== KETTU_SSO_COOKIE_NAME) return;
    const epoch = ++generation;
    // Electron 的 Cookie API 是异步的。先同步阻断请求、销毁旧页，立即发起两边的删除。
    freeze();
    tabManager.closeKettuTabs(null, !removed || cause === 'overwrite');
    const removals = Promise.allSettled(scopes.map(scope =>
      kettuSessions[scope].cookies.remove(config.origin, KETTU_SSO_COOKIE_NAME)));
    serialize(async () => {
      const results = await removals;
      if (disposed || epoch !== generation) return;
      // 303 跳转可能已排队创建新标签，不能误关新一代的入口。
      const closed = () => {};
      if ((removed && cause !== 'overwrite') || results.some(r => r.status === 'rejected')) {
        await reset(closed);
        return;
      }
      try {
        await Promise.all(scopes.map(scope => clearOriginCookies(kettuSessions[scope], config.origin)));
      } catch {
        await reset(closed);
        return;
      }
      await identify(epoch, closed);
    }).catch(() => {});
  }

  workspaceSession.cookies.on('changed', changed);
  const timer = setInterval(() => {
    if (!tabManager.hasKettuTabs()) return;
    const epoch = generation;
    serialize(() => identify(epoch)).catch(() => {});
  }, 5000);
  timer.unref();
  return {
    prepare,
    dispose() {
      disposed = true;
      freeze();
      generation += 1;
      clearInterval(timer);
      workspaceSession.cookies.removeListener('changed', changed);
    },
  };
}

module.exports = { createKettuAccess };
