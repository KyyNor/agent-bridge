'use strict';

const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { win32 } = require('node:path');

async function restartClient(app, {
  platform = process.platform,
  launcher = process.env.PORTABLE_EXECUTABLE_FILE,
  spawnProcess = spawn,
} = {}) {
  if (app.isPackaged && platform === 'win32') {
    // NSIS sets this to the outer EXE and removes the current runtime when Electron exits.
    if (!launcher || !win32.isAbsolute(launcher) || win32.extname(launcher).toLowerCase() !== '.exe') {
      throw new Error('Missing portable launcher');
    }
    const child = spawnProcess(launcher, [], {
      cwd: win32.dirname(launcher),
      detached: true,
      stdio: 'ignore',
    });
    await once(child, 'spawn');
    child.unref();
  } else {
    app.relaunch();
  }
  app.exit(0);
}

module.exports = { restartClient };
