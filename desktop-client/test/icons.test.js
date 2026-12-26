'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const zlib = require('node:zlib');

const {
  APP_ICON_PATHS,
  iconPathForTheme,
  applyThemeIcon,
} = require('../src/clientApp');

function readPngInfo(filePath) {
  const data = fs.readFileSync(filePath);
  assert.equal(data.subarray(0, 8).toString('hex'), '89504e470d0a1a0a', 'PNG 签名');
  const width = data.readUInt32BE(16);
  const height = data.readUInt32BE(20);
  const bitDepth = data[24];
  const colorType = data[25];
  return { data, width, height, bitDepth, colorType };
}

function decodeFirstAndLastPixelAlpha(data, width, height) {
  let pos = 8;
  let colorType = 6;
  let bitDepth = 8;
  let idat = Buffer.alloc(0);
  while (pos < data.length) {
    const length = data.readUInt32BE(pos);
    const type = data.subarray(pos + 4, pos + 8).toString('ascii');
    const chunk = data.subarray(pos + 8, pos + 8 + length);
    pos += 12 + length;
    if (type === 'IHDR') {
      bitDepth = chunk[8];
      colorType = chunk[9];
    } else if (type === 'IDAT') {
      idat = Buffer.concat([idat, chunk]);
    } else if (type === 'IEND') break;
  }
  assert.equal(bitDepth, 8);
  assert.equal(colorType, 6);
  const bpp = 4;
  const stride = width * bpp;
  const raw = zlib.inflateSync(idat);
  const paeth = (a, b, c) => {
    const p = a + b - c;
    const pa = Math.abs(p - a);
    const pb = Math.abs(p - b);
    const pc = Math.abs(p - c);
    if (pa <= pb && pa <= pc) return a;
    return pb <= pc ? b : c;
  };
  const rows = [];
  let idx = 0;
  let prev = Buffer.alloc(stride);
  for (let y = 0; y < height; y += 1) {
    const filter = raw[idx];
    idx += 1;
    const line = Buffer.from(raw.subarray(idx, idx + stride));
    idx += stride;
    for (let i = 0; i < stride; i += 1) {
      const a = i >= bpp ? line[i - bpp] : 0;
      const b = prev[i];
      const c = i >= bpp ? prev[i - bpp] : 0;
      if (filter === 1) line[i] = (line[i] + a) & 0xff;
      else if (filter === 2) line[i] = (line[i] + b) & 0xff;
      else if (filter === 3) line[i] = (line[i] + ((a + b) >> 1)) & 0xff;
      else if (filter === 4) line[i] = (line[i] + paeth(a, b, c)) & 0xff;
    }
    rows.push(line);
    prev = line;
  }
  const alphaAt = (x, y) => rows[y][x * bpp + 3];
  return {
    topLeft: alphaAt(0, 0),
    topRight: alphaAt(width - 1, 0),
    bottomLeft: alphaAt(0, height - 1),
    bottomRight: alphaAt(width - 1, height - 1),
    center: alphaAt(Math.floor(width / 2), Math.floor(height / 2)),
  };
}

test('sol-06 图标资源存在、尺寸有效、RGBA 且四角透明', () => {
  for (const [theme, filePath] of Object.entries(APP_ICON_PATHS)) {
    assert.equal(path.basename(filePath), `icon-${theme}.png`);
    assert.equal(fs.existsSync(filePath), true, `缺少 ${theme} 图标`);
    const info = readPngInfo(filePath);
    assert.equal(info.width, 512);
    assert.equal(info.height, 512);
    assert.equal(info.bitDepth, 8);
    assert.equal(info.colorType, 6, '必须为带透明通道的 RGBA');
    const alpha = decodeFirstAndLastPixelAlpha(info.data, info.width, info.height);
    assert.equal(alpha.topLeft, 0);
    assert.equal(alpha.topRight, 0);
    assert.equal(alpha.bottomLeft, 0);
    assert.equal(alpha.bottomRight, 0);
    assert.equal(alpha.center, 255);
  }
  for (const name of ['icon-light-256.png', 'icon-dark-256.png']) {
    const info = readPngInfo(path.join(__dirname, '..', 'src', 'assets', name));
    assert.equal(info.width, 256);
    assert.equal(info.height, 256);
    assert.equal(info.colorType, 6);
  }
});

test('iconPathForTheme / applyThemeIcon：主题切换按平台切换窗口或 dock 图标且不报错', () => {
  assert.equal(iconPathForTheme('light'), APP_ICON_PATHS.light);
  assert.equal(iconPathForTheme('dark'), APP_ICON_PATHS.dark);
  assert.equal(iconPathForTheme('unknown'), APP_ICON_PATHS.light);

  const dockCalls = [];
  const winCalls = [];
  const app = {
    dock: {
      setIcon: (value) => dockCalls.push(value),
    },
  };
  const shellWindow = {
    isDestroyed: () => false,
    setIcon: (value) => winCalls.push(value),
  };

  // macOS: 只走 app.dock.setIcon
  assert.equal(
    applyThemeIcon({ theme: 'dark', app, shellWindow, platform: 'darwin' }),
    APP_ICON_PATHS.dark,
  );
  assert.deepEqual(dockCalls, [APP_ICON_PATHS.dark]);
  assert.deepEqual(winCalls, []);

  // macOS 无 dock 时不抛错
  assert.doesNotThrow(() =>
    applyThemeIcon({ theme: 'light', app: {}, shellWindow, platform: 'darwin' }),
  );

  // Windows / Linux: 只走 shellWindow.setIcon
  dockCalls.length = 0;
  assert.equal(
    applyThemeIcon({ theme: 'light', app, shellWindow, platform: 'win32' }),
    APP_ICON_PATHS.light,
  );
  assert.deepEqual(winCalls, [APP_ICON_PATHS.light]);
  assert.deepEqual(dockCalls, []);

  // Linux 同样，且已销毁窗口不调用 setIcon
  winCalls.length = 0;
  applyThemeIcon({
    theme: 'dark',
    app,
    shellWindow: { isDestroyed: () => true, setIcon: (v) => winCalls.push(v) },
    platform: 'linux',
  });
  assert.deepEqual(winCalls, []);

  // 无窗口/无 setIcon 时不抛错
  assert.doesNotThrow(() =>
    applyThemeIcon({ theme: 'dark', app: {}, shellWindow: null, platform: 'linux' }),
  );
});
