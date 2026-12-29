window.__ModuleLoader__.load({
  id: 'agent-bridge-dsh-completion-client',
  factory: () => ({
    inject: ['sessions', 'layout', 'uiWorkspace'],
    apply(ctx) {
      if (window.location.pathname !== '/agent-workspace/') return;
      const prefix = '#agent-bridge-session=';
      const openPrefix = '#agent-bridge-open=';
      const valid = (value) => typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value);
      const list = ctx.sessions.list;
      const panels = ctx.layout.panelInfo;
      const running = new Map();
      let requested = window.location.hash.startsWith(openPrefix)
        ? window.location.hash.slice(openPrefix.length) : undefined;

      function syncLocation() {
        const rows = list.getSnapshot().byId;
        if (valid(requested)) {
          if (!Object.hasOwn(rows, requested)) return;
          const target = requested;
          requested = undefined;
          ctx.uiWorkspace.openSession(target);
        }
        const current = Object.values(rows).find((item) => item.retainedBy.mainView > 0);
        if (current?.running && !running.has(current.id)) {
          // 离开当前会话仍跟完已经开始的这一轮。
          const active = { reference: null, timer: null };
          running.set(current.id, active);
          active.reference = ctx.sessions.retain(current.id, { source: 'agentBridgeCompletion' });
          void active.reference.ready.catch(() => console.warn('工作台完成事件会话订阅未就绪'));
        }
        for (const [id, active] of running) {
          if (rows[id]?.running) {
            clearTimeout(active.timer);
            active.timer = null;
          } else if (active.timer === null) {
            active.timer = setTimeout(() => {
              running.delete(id);
              active.reference?.release();
            }, 2000);
          }
        }
        const shown = panels.getSnapshot().activePanelId === null ? current?.id : undefined;
        const hash = valid(shown) ? prefix + shown : '';
        if (window.location.hash === hash) return;
        if (window.location.hash && !window.location.hash.startsWith(prefix)
            && !window.location.hash.startsWith(openPrefix)) return;
        const url = new URL(window.location.href);
        url.hash = hash;
        window.history.replaceState(window.history.state, '', url);
      }

      ctx.effect(() => {
        const stopSessions = list.subscribe(syncLocation);
        const stopPanels = panels.subscribe(syncLocation);
        syncLocation();
        return () => {
          stopSessions();
          stopPanels();
          for (const active of running.values()) {
            clearTimeout(active.timer);
            active.reference?.release();
          }
          running.clear();
        };
      });
    },
  }),
});
