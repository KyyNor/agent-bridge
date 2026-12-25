'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('agentsMenu', {
  choose: (agent) => ipcRenderer.invoke('shell:agents-menu-choose', agent),
  close: () => ipcRenderer.send('shell:close-agents-menu'),
});
