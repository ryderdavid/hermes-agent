/**
 * Preload of an MCP App host page (mcp-app-host-page.ts). It runs in the host page's main frame only (no node
 * integration in subframes), so the app's sandboxed frame never sees it. Two calls: hand a message from the
 * view's own frame to main, and receive messages for the view. No other Electron or Node API reaches the page.
 */
import { contextBridge, ipcRenderer } from 'electron'

// Kept literal: a sandboxed preload cannot require local modules.
const FROM_VIEW = 'hermes:mcp-app-view:from-view'
const TO_VIEW = 'hermes:mcp-app-view:to-view'
// The gateway drops a view message over 256 kB; a far larger one is not worth carrying over IPC.
const MAX_MESSAGE_CHARS = 1024 * 1024

contextBridge.exposeInMainWorld('hermesMcpHost', {
  send: (message: unknown) => {
    let text: string | undefined

    try {
      text = JSON.stringify(message)
    } catch {
      return
    }

    if (typeof text === 'string' && text.length <= MAX_MESSAGE_CHARS) {
      ipcRenderer.send(FROM_VIEW, JSON.parse(text))
    }
  },
  onMessage: (callback: (message: unknown) => void) => {
    ipcRenderer.removeAllListeners(TO_VIEW)
    ipcRenderer.on(TO_VIEW, (_event, message) => callback(message))
  }
})
