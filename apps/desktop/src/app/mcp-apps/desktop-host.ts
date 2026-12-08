/**
 * Hermes.app as an MCP App desktop host (openspec mcp-apps-host, design M7 to M9; docs/ui-surfaces.md §14a).
 *
 * - Advertises `mcp_app` version 1 for every server and `ui.mcp.desktop_host`, only where this Electron passed
 *   the hostile-page gate (`hermesDesktop.mcpApps.enabled`).
 * - Opens a view: reads the document through `ui.mcp.resource`, then asks main for a locked-down view window.
 *   A view opens once when an `mcp_app` surface is stored in a chat this connection views (`ui.surface.snapshot`),
 *   or when "Open on the Mac" pushes it.
 * - Relays: what a view's own frame posts comes from main with its gesture age and goes to the gateway through
 *   the shared transport; the mediator's decision is applied unchanged. Nothing here decides anything.
 * - "Open on the Mac": `ui.mcp.desktop_open` opens that session in a window and the view beside it.
 */
import {
  MCP_APP_RENDERER, MCP_DESKTOP_OPEN_EVENT, type McpAppDecision, mcpAppDesktopSurfaces, McpAppTransport
} from '@hermes/shared/mcp-app-transport'

/** The gateway's snapshot of one stored surface, sent to the viewers of its session. */
const SURFACE_SNAPSHOT_EVENT = 'ui.surface.snapshot'

type DesktopMcpApps = NonNullable<NonNullable<Window['hermesDesktop']>['mcpApps']>

/** The slice of the gateway client this host uses. */
export interface McpAppGateway {
  request<T>(method: string, params?: Record<string, unknown>): Promise<T>
  onEvent(handler: (event: { type: string; payload?: unknown; session_id?: string }) => void): () => void
}

export interface McpAppHostDeps {
  bridge: DesktopMcpApps | null
  openSession: (sessionKey: string) => Promise<unknown> | void
  openLink: (url: string) => Promise<unknown> | void
  /** Show a short note when a view cannot be displayed (the gateway's own words). */
  note: (message: string) => void
  hostContext: () => Record<string, unknown>
}

interface ResourceResult {
  status: string
  note?: null | string
  html?: null | string
  csp?: unknown
  display_mode?: null | string
}

function desktopBridge(): DesktopMcpApps | null {
  return typeof window !== 'undefined' ? window.hermesDesktop?.mcpApps ?? null : null
}

export function mcpAppsEnabled(bridge: DesktopMcpApps | null = desktopBridge()): boolean {
  return bridge?.enabled === true
}

// The connections a host is installed on: only they advertise, so the gateway never pushes "Open on the Mac"
// to a connection that would ignore it.
const hosting = new WeakSet<object>()

/** `client.capabilities.surfaces` for one connection: a desktop host when it hosts views, else nothing. */
export function mcpAppSurfacesAdvertisement(gateway: object): Record<string, unknown> | null {
  return hosting.has(gateway) ? mcpAppDesktopSurfaces() : null
}

function defaultHostContext(): Record<string, unknown> {
  const dark = typeof document !== 'undefined' && document.documentElement.classList.contains('dark')

  return {
    theme: dark ? 'dark' : 'light',
    platform: 'desktop',
    displayMode: 'inline',
    availableDisplayModes: ['inline', 'fullscreen'],
    locale: typeof navigator !== 'undefined' ? navigator.language : 'en',
    timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    userAgent: 'Hermes Desktop'
  }
}

/** Install the host on one gateway connection; returns the uninstaller. */
export function installMcpAppDesktopHost(gateway: McpAppGateway, overrides: Partial<McpAppHostDeps> = {}): () => void {
  const deps: McpAppHostDeps = {
    bridge: desktopBridge(),
    openSession: sessionKey => void import('@/store/windows').then(({ openSessionInNewWindow }) => openSessionInNewWindow(sessionKey)),
    openLink: url => window.hermesDesktop?.openExternal(url),
    note: message => void import('@/store/notifications').then(({ notify }) => notify({ kind: 'info', message })),
    hostContext: defaultHostContext,
    ...overrides
  }

  const bridge = deps.bridge

  if (!mcpAppsEnabled(bridge) || !bridge) {
    return () => {}
  }

  const transports = new Map<string, McpAppTransport>()
  // What a view posts while it is still opening (its ui/initialize comes the moment it loads, before open()
  // resolves and its transport exists), held per surface and forwarded in order once the transport is made.
  // Main names a view by its surface id. (hermes-agent-dc5.18 live check: the handshake was lost.)
  const early = new Map<string, Array<{ gestureAgeMs: null | number; message: unknown }>>()
  hosting.add(gateway)

  async function openView(sessionId: string, surfaceId: string): Promise<void> {
    const resource = await gateway.request<ResourceResult>('ui.mcp.resource', { session_id: sessionId, surface_id: surfaceId })

    if (resource.status !== 'ok' || typeof resource.html !== 'string') {
      if (resource.note) {
        deps.note(resource.note)
      }

      return
    }

    early.set(surfaceId, [])
    let opened: Awaited<ReturnType<DesktopMcpApps['open']>>

    try {
      opened = await bridge!.open({ surfaceId, html: resource.html, csp: resource.csp ?? null })
    } catch (error) {
      early.delete(surfaceId)
      throw error
    }

    const held = early.get(surfaceId) ?? []
    early.delete(surfaceId)

    if (!opened.opened || !opened.viewId || opened.existing) {
      return
    }

    const viewId = opened.viewId
    let displayMode = resource.display_mode === 'fullscreen' ? 'fullscreen' : 'inline'
    transports.set(viewId, new McpAppTransport({
      request: (method, params) => gateway.request<McpAppDecision>(method, params),
      sessionId,
      surfaceId,
      hostContext: () => ({ ...deps.hostContext(), displayMode }),
      port: {
        post: message => bridge!.post(viewId, message),
        openLink: url => void deps.openLink(url),
        resize: size => bridge!.resize(viewId, size),
        displayMode: mode => {
          displayMode = mode
          bridge!.setDisplayMode(viewId, mode)
        }
      }
    }))

    for (const { message, gestureAgeMs } of held) {
      void transports.get(viewId)?.forward(message, gestureAgeMs)
    }
  }

  const offMessage = bridge.onViewMessage(({ viewId, message, gestureAgeMs }) => {
    const transport = transports.get(viewId)

    if (transport) {
      void transport.forward(message, gestureAgeMs)
    } else {
      early.get(viewId)?.push({ message, gestureAgeMs })
    }
  })

  const offClosed = bridge.onClosed(({ viewId }) => {
    transports.get(viewId)?.close()
    transports.delete(viewId)
  })

  // App surfaces of this connection's own chats already opened once: a later snapshot of the same surface (its
  // stored model context changed) never reopens a view the owner closed.
  const shown = new Set<string>()

  const offEvent = gateway.onEvent(event => {
    if (event.type === SURFACE_SNAPSHOT_EVENT) {
      // A view stored in a chat this connection views (the gateway sends snapshots only to its viewers).
      const surface = ((event.payload ?? {}) as { surface?: { surface_id?: unknown; renderer?: unknown; status?: unknown } }).surface

      if (typeof event.session_id !== 'string' || !event.session_id || surface?.renderer !== MCP_APP_RENDERER ||
        surface.status !== 'ready' || typeof surface.surface_id !== 'string') {
        return
      }

      const key = `${event.session_id}\u0000${surface.surface_id}`

      if (shown.has(key)) {
        return
      }

      shown.add(key)
      void openView(event.session_id, surface.surface_id).catch(error => console.warn('[mcp-app] could not open the view', error))

      return
    }

    if (event.type !== MCP_DESKTOP_OPEN_EVENT) {
      return
    }

    const payload = (event.payload ?? {}) as { session_id?: unknown; session_key?: unknown; surface_id?: unknown }

    if (typeof payload.session_id !== 'string' || typeof payload.surface_id !== 'string') {
      return
    }

    if (typeof payload.session_key === 'string' && payload.session_key) {
      void deps.openSession(payload.session_key)
    }

    void openView(payload.session_id, payload.surface_id).catch(error => console.warn('[mcp-app] could not open the view', error))
  })

  // A theme change reaches every open view as `ui/notifications/host-context-changed`.
  let theme = deps.hostContext().theme

  const observer = typeof MutationObserver === 'function' && typeof document !== 'undefined'
    ? new MutationObserver(() => {
      const next = deps.hostContext().theme

      if (next !== theme) {
        theme = next
        transports.forEach(transport => transport.notifyHostContext({ theme: next }))
      }
    })
    : null

  observer?.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] })

  return () => {
    hosting.delete(gateway)
    observer?.disconnect()
    offEvent()
    offMessage()
    offClosed()
    transports.forEach((transport, viewId) => {
      void transport.teardown('host_closed').finally(() => bridge.close(viewId))
    })
    transports.clear()
  }
}
