/**
 * IPC between the Hermes renderer and MCP App views (openspec mcp-apps-host, design M8). Transport only: these
 * handlers open and close view windows, carry a view's messages to the renderer that opened it (where the
 * shared transport forwards them to the gateway's mediator) and carry the mediator's output back. They never
 * read a message's method or decide anything about it; mcp-app-host-ipc.test.ts keeps it that way.
 */
import type { IpcMain, WebContents } from 'electron'

import type { McpAppView, McpAppViewOptions, McpAppViewSpec } from './mcp-app-host'

export const MCP_APP_IPC = {
  open: 'hermes:mcp-app:open',
  post: 'hermes:mcp-app:post',
  resize: 'hermes:mcp-app:resize',
  displayMode: 'hermes:mcp-app:display-mode',
  close: 'hermes:mcp-app:close',
  viewMessage: 'hermes:mcp-app:view-message',
  closed: 'hermes:mcp-app:closed'
} as const

export interface McpAppIpcDeps {
  ipcMain: Pick<IpcMain, 'handle' | 'on'>
  /** The hostile-page gate (mcp-app-gate.ts). */
  enabled: () => boolean
  openView: (spec: McpAppViewSpec, options: McpAppViewOptions) => Promise<McpAppView>
  preloadPath: string
  devTools: boolean
}

interface Entry {
  view: McpAppView
  owner: WebContents
}

const isString = (value: unknown): value is string => typeof value === 'string' && value.length > 0

function specFrom(raw: unknown): McpAppViewSpec | null {
  const value = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null

  if (!value || !isString(value.surfaceId) || typeof value.html !== 'string') {
    return null
  }

  return {
    surfaceId: value.surfaceId,
    html: value.html,
    title: typeof value.title === 'string' ? value.title.slice(0, 200) : undefined,
    csp: value.csp && typeof value.csp === 'object' ? (value.csp as McpAppViewSpec['csp']) : null
  }
}

export function registerMcpAppIpc(deps: McpAppIpcDeps): { views: Map<string, Entry> } {
  const views = new Map<string, Entry>()
  const opening = new Map<string, Promise<unknown>>()

  // Only the renderer that opened a view may drive it.
  const owned = (sender: WebContents, viewId: unknown): Entry | null => {
    const entry = isString(viewId) ? views.get(viewId) : undefined

    return entry && entry.owner === sender ? entry : null
  }

  deps.ipcMain.handle(MCP_APP_IPC.open, async (event, raw) => {
    if (!deps.enabled()) {
      return { opened: false, reason: 'disabled' }
    }

    const spec = specFrom(raw)

    if (!spec) {
      return { opened: false, reason: 'invalid' }
    }

    const viewId = spec.surfaceId
    const existing = views.get(viewId)

    if (existing) {
      existing.view.window.focus()

      return { opened: true, viewId, existing: true }
    }

    // A second open of the same surface while the first is still starting waits for it.
    if (opening.has(viewId)) {
      await opening.get(viewId)

      return views.has(viewId) ? { opened: true, viewId, existing: true } : { opened: false, reason: 'failed' }
    }

    const owner = event.sender

    const start = deps.openView(spec, {
      preloadPath: deps.preloadPath,
      devTools: deps.devTools,
      onViewMessage: (_view, message, gestureAgeMs) => {
        if (!owner.isDestroyed()) {
          owner.send(MCP_APP_IPC.viewMessage, { viewId, message, gestureAgeMs })
        }
      },
      onClosed: () => {
        views.delete(viewId)

        if (!owner.isDestroyed()) {
          owner.send(MCP_APP_IPC.closed, { viewId })
        }
      }
    })

    opening.set(viewId, start)

    try {
      const view = await start
      views.set(viewId, { view, owner })
      // The renderer that opened it going away closes its views.
      owner.once('destroyed', () => void view.close())

      return { opened: true, viewId }
    } catch {
      return { opened: false, reason: 'failed' }
    } finally {
      opening.delete(viewId)
    }
  })

  deps.ipcMain.on(MCP_APP_IPC.post, (event, viewId, message) => {
    owned(event.sender, viewId)?.view.post(message)
  })

  deps.ipcMain.on(MCP_APP_IPC.resize, (event, viewId, size) => {
    const entry = owned(event.sender, viewId)

    if (entry && size && typeof size === 'object') {
      const { width, height } = size as { height?: unknown; width?: unknown }
      entry.view.resize({
        ...(typeof width === 'number' ? { width } : {}),
        ...(typeof height === 'number' ? { height } : {})
      })
    }
  })

  deps.ipcMain.on(MCP_APP_IPC.displayMode, (event, viewId, mode) => {
    if (typeof mode === 'string') {
      owned(event.sender, viewId)?.view.setDisplayMode(mode)
    }
  })

  deps.ipcMain.handle(MCP_APP_IPC.close, async (event, viewId) => {
    const entry = owned(event.sender, viewId)

    if (entry) {
      await entry.view.close()
    }

    return { closed: Boolean(entry) }
  })

  return { views }
}
