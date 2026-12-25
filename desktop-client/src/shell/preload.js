'use strict';

const { contextBridge, ipcRenderer } = require('electron');

function subscribe(channel, callback) {
  const listener = (_event, payload) => callback(payload);
  ipcRenderer.on(channel, listener);
  return () => ipcRenderer.removeListener(channel, listener);
}

contextBridge.exposeInMainWorld('agentBridgeShell', {
  getState: () => ipcRenderer.invoke('shell:get-state'),
  action: (type, payload) => ipcRenderer.invoke('shell:action', { type, payload }),
  setContentTop: (value) => ipcRenderer.send('shell:set-content-top', value),
  onState: (callback) => subscribe('shell:state', callback),
  onNotice: (callback) => subscribe('shell:notice', callback),
  onOpenPaste: (callback) => subscribe('shell:open-paste', callback),
  onOpenAgents: (callback) => subscribe('shell:open-agents', callback),
  openAgentsMenu: (anchor) => ipcRenderer.invoke('shell:open-agents-menu', anchor),
  closeAgentsMenu: () => ipcRenderer.send('shell:close-agents-menu'),
  onAgentsMenuState: (callback) => subscribe('shell:agents-menu-state', callback),
});
