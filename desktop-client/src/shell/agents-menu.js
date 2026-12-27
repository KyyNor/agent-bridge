'use strict';

(() => {
  const params = new URLSearchParams(window.location.search);
  const theme = params.get('theme') === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', theme);

  const api = window.agentsMenu;
  const items = Array.from(document.querySelectorAll('.agents-menu-item'));
  let busy = false;

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      api.close();
      return;
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (!items.length) return;
      const current = items.indexOf(document.activeElement);
      const delta = event.key === 'ArrowDown' ? 1 : -1;
      const next = (current + delta + items.length) % items.length;
      items[next].focus();
    }
  });

  for (const item of items) {
    item.addEventListener('click', async () => {
      if (busy) return;
      busy = true;
      const agent = item.getAttribute('data-agent') || '';
      try {
        await api.choose(agent);
      } catch {
        api.close();
      } finally {
        busy = false;
      }
    });
  }
})();
