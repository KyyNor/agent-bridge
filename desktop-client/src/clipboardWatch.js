'use strict';

/**
 * 剪贴板自动识别与手动粘贴兜底。
 *
 * 只接受精确匹配当前服务器 origin、路径 /agent-client/bootstrap 且 ticket 合法的
 * 一条链接；消费记录只保存 ticket 的 SHA-256 摘要（最多 200 条），不保留明文票据。
 */

const crypto = require('node:crypto');

const BOOTSTRAP_PATH = '/agent-client/bootstrap';
const TICKET_PATTERN = /^[A-Za-z0-9._~-]+$/;

function sha256Hex(value) {
  return crypto.createHash('sha256').update(String(value)).digest('hex');
}

function extractBootstrapLink(text, allowedOrigin) {
  if (typeof text !== 'string') return null;
  const raw = text.trim();
  if (!raw || /\s/.test(raw)) return null;
  let url;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if (url.protocol !== 'http:') return null;
  if (url.username || url.password) return null;
  if (url.origin !== allowedOrigin) return null;
  if (url.pathname !== BOOTSTRAP_PATH) return null;
  if (url.hash || raw.includes('#')) return null;
  // 仅允许单个 ticket 参数，避免 ?ticket=a&ticket=b 导致客户端去重摘要与后端消费值错位。
  const params = Array.from(url.searchParams.entries());
  if (params.length !== 1 || params[0][0] !== 'ticket') return null;
  const ticket = params[0][1];
  if (!ticket || !TICKET_PATTERN.test(ticket)) return null;
  return {
    url: url.toString(),
    ticketHash: sha256Hex(ticket),
  };
}

function createClipboardWatcher(options) {
  const {
    clipboard,
    allowedOrigin,
    onOpen,
    onNotice = () => {},
    maxConsumed = 200,
  } = options;
  const consumed = new Set();
  const consumedOrder = [];
  let checking = false;

  // Electron 45 起主进程 clipboard.readText / writeText 改为 Promise 语义；
  // 同时兼容测试与旧版本使用的同步返回值。
  function settle(value) {
    return value && typeof value.then === 'function' ? value : Promise.resolve(value);
  }

  async function readClipboardText() {
    return String((await settle(clipboard.readText())) ?? '');
  }

  async function writeClipboardText(value) {
    await settle(clipboard.writeText(value));
  }

  function remember(hash) {
    consumed.add(hash);
    consumedOrder.push(hash);
    while (consumedOrder.length > maxConsumed) {
      const oldest = consumedOrder.shift();
      if (oldest) consumed.delete(oldest);
    }
  }

  async function clearClipboardIfUnchanged(originalText) {
    try {
      const expected = String(originalText || '').trim();
      const current = (await readClipboardText()).trim();
      if (expected && current === expected) await writeClipboardText('');
    } catch {
      /* 剪贴板可能被占用或无权限，不影响打开 */
    }
  }

  function openMatch(match, source) {
    remember(match.ticketHash);
    onOpen({ url: match.url, ticketHash: match.ticketHash, source });
  }

  async function check() {
    if (checking) return null;
    checking = true;
    try {
      let text;
      try {
        text = await readClipboardText();
      } catch {
        return null;
      }
      const match = extractBootstrapLink(text, allowedOrigin);
      if (!match) return null;
      if (consumed.has(match.ticketHash)) return null;
      await clearClipboardIfUnchanged(text);
      openMatch(match, 'clipboard');
      onNotice('已从剪贴板识别直达链接，正在打开工作台…', { kind: 'info', duration: 2500 });
      return match;
    } finally {
      checking = false;
    }
  }

  async function submitManual(text) {
    const match = extractBootstrapLink(text, allowedOrigin);
    if (!match) {
      return {
        ok: false,
        error: `不是当前服务器的合法直达链接，请粘贴 ${allowedOrigin}${BOOTSTRAP_PATH}?ticket=...`,
      };
    }
    if (consumed.has(match.ticketHash)) {
      return {
        ok: false,
        error: '该直达链接已经在本次客户端会话中使用过，请回到 Agent Bridge 重新复制。',
      };
    }
    await clearClipboardIfUnchanged(String(text || ''));
    openMatch(match, 'manual');
    return { ok: true };
  }

  return {
    check,
    submitManual,
    hasConsumed: (hash) => consumed.has(hash),
    consumedCount: () => consumed.size,
  };
}

module.exports = {
  BOOTSTRAP_PATH,
  TICKET_PATTERN,
  extractBootstrapLink,
  createClipboardWatcher,
};
