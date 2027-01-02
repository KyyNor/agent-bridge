'use strict';

const {
  KETTU_SSO_COOKIE_NAME, authorizeKettuWorkspace, clearKettuPartitionData,
  clearOriginCookies, copyOriginCookies, syncKettuPartition,
} = require('./kettuPartitions');

/** 两个分区共享账号和绑定文件。换号、同步和授权按顺序执行，Cookie 变更立即中断旧页面。 */
function createKettuAccess({ config, workspaceSession, kettuSessions, tabManager, userAgent, bindings, persist }) {
  const scopes = ['personal', 'shared'];
  let pending = Promise.resolve();
  let generation = 0;
  let currentUser = '';
  let currentToken = '';
  let disposed = false;

  function serialize(action) {
    const task = pending.then(action);
    pending = task.catch(() => {});
    return task;
  }

  async function reset(closeTabs = () => tabManager.closeKettuTabs()) {
    closeTabs();
    currentUser = '';
    currentToken = '';
    for (const scope of scopes) delete bindings[scope];
    const saved = persist(bindings);
    const results = await Promise.allSettled(
      scopes.map(scope => clearKettuPartitionData(kettuSessions[scope], config.origin)),
    );
    const failure = results.find(result => result.status === 'rejected');
    if (failure) throw failure.reason;
    if (saved === false) throw new Error('无法保存 Kettu 分区绑定记录');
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

  async function identify(epoch, closeTabs, snapshot) {
    const { user, token } = snapshot || await readIdentity();
    if (epoch !== generation || disposed) throw new Error('登录状态已经变化');
    if (!user || !token) {
      await reset();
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

  function prepare(route, context = {}) {
    const epoch = generation;
    return serialize(async () => {
      const { scope, profileKey } = route;
      const userId = await identify(epoch, () => tabManager.closeKettuTabs(context.initializing ? context.tabId : null));
      const kettuSession = kettuSessions[scope];
      try {
        await syncKettuPartition({
          kettuSession, workspaceSession, config, scope, userId,
          bindings, onBindingsChange: persist, expectedToken: currentToken,
        });
        if (disposed || epoch !== generation) throw new Error('登录状态已经变化');
        if (!context.syncOnly) {
          await authorizeKettuWorkspace({ workspaceSession: kettuSession, config, scope, profileKey, userAgent });
        }
        if (disposed || epoch !== generation) throw new Error('登录状态已经变化');
      } catch (error) {
        if (disposed || epoch !== generation || error.status === 401) {
          await clearOriginCookies(kettuSession, config.origin);
          if (epoch === generation) tabManager.closeKettuTabs();
          else tabManager.closeTab(context.tabId);
        }
        throw error;
      }
    });
  }

  function changed(_event, cookie, cause, removed) {
    if (disposed || cookie.name !== KETTU_SSO_COOKIE_NAME || (removed && cause === 'overwrite')) return;
    if (!removed && currentToken === cookie.value) return;
    generation += 1;
    if (!currentUser && !tabManager.hasKettuTabs()) return;
    const epoch = generation;
    // 只销毁发生变化时已存在的标签，保留此次 303 紧接着创建的新账号入口。
    const previousIds = tabManager.tabs.filter(tab => tab.kettuScope).map(tab => tab.id);
    const closePrevious = () => previousIds.forEach(id => tabManager.closeTab(id));
    if (removed) {
      closePrevious();
      serialize(() => reset(closePrevious)).catch(() => {});
      return;
    }
    // 再次兑换同一账号的直达票据也会刷新 Cookie。先核对本人，不能误关另一范围的标签。
    readIdentity().then(snapshot => {
      if (epoch !== generation || disposed) return;
      if (snapshot.user !== currentUser || !snapshot.token) closePrevious();
      return serialize(async () => {
        const user = await identify(epoch, closePrevious, snapshot);
        for (const scope of scopes) {
          if (bindings[scope] !== user) continue;
          await copyOriginCookies(workspaceSession, kettuSessions[scope], config.origin, {
            expectedToken: snapshot.token,
          });
        }
      });
    }).catch(() => {
      if (epoch === generation && !disposed) closePrevious();
    });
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
      generation += 1;
      clearInterval(timer);
      workspaceSession.cookies.removeListener('changed', changed);
    },
  };
}

module.exports = { createKettuAccess };
