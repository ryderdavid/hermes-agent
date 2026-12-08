import { describe, expect, it, vi } from 'vitest'

import { installMcpAppDesktopHost, type McpAppGateway, mcpAppSurfacesAdvertisement } from './desktop-host'

type Handler = (event: { type: string; payload?: unknown; session_id?: string }) => void

function setup(enabled = true, resource: Record<string, unknown> = { status: 'ok', html: '<p>app</p>', csp: { connectDomains: [] } }) {
  let onEvent: Handler = () => {}

  let onViewMessage: (payload: { gestureAgeMs: null | number; message: unknown; viewId: string }) => void = () => {}
  const requests: Array<[string, Record<string, unknown> | undefined]> = []

  const gateway = {
    request: vi.fn(async (method: string, params?: Record<string, unknown>) => {
      requests.push([method, params])

      if (method === 'ui.mcp.resource') {
        return resource
      }

      return { decision: 'allowed', reply: { jsonrpc: '2.0', id: 1, result: { protocolVersion: '2026-01-26' } }, apply: null }
    }),
    onEvent: (handler: Handler) => {
      onEvent = handler

      return () => {}
    }
  }

  const bridge = {
    enabled,
    open: vi.fn(async (spec: { surfaceId: string }) => ({ opened: true, viewId: spec.surfaceId })),
    post: vi.fn(),
    resize: vi.fn(),
    setDisplayMode: vi.fn(),
    close: vi.fn(async () => ({ closed: true })),
    onViewMessage: (callback: typeof onViewMessage) => {
      onViewMessage = callback

      return () => {}
    },
    onClosed: () => () => {}
  }

  const deps = { bridge, openSession: vi.fn(), openLink: vi.fn(), note: vi.fn(), hostContext: () => ({ theme: 'light', platform: 'desktop' }) }
  const off = installMcpAppDesktopHost(gateway as unknown as McpAppGateway, deps)
  const push = (payload: unknown) => onEvent({ type: 'ui.mcp.desktop_open', payload })

  const snapshot = (sessionId: string, surface: Record<string, unknown>) =>
    onEvent({ type: 'ui.surface.snapshot', session_id: sessionId, payload: { surface } })

  const flush = () => new Promise(resolve => setTimeout(resolve, 0))

  return { bridge, deps, flush, gateway, off, push, requests, snapshot, viewMessage: (p: Parameters<typeof onViewMessage>[0]) => onViewMessage(p) }
}

describe('Hermes.app MCP App desktop host', () => {
  it('advertises mcp_app for every server and ui.mcp.desktop_host only on a connection it hosts', () => {
    const { gateway, off } = setup()

    expect(mcpAppSurfacesAdvertisement(gateway)).toEqual({
      schema: 1, renderers: { mcp_app: { versions: ['1'] } }, capabilities: ['ui.mcp.desktop_host']
    })
    expect(mcpAppSurfacesAdvertisement({})).toBeNull()
    off()
    expect(mcpAppSurfacesAdvertisement(gateway)).toBeNull()
  })

  it('installs nothing and advertises nothing while the hostile-page gate is closed', () => {
    const { bridge, gateway, push } = setup(false)

    push({ session_id: 's1', session_key: 'k1', surface_id: 'mcp:w:1' })
    expect(mcpAppSurfacesAdvertisement(gateway)).toBeNull()
    expect(gateway.request).not.toHaveBeenCalled()
    expect(bridge.open).not.toHaveBeenCalled()
  })

  it('opens an app view stored in a chat it views once, from the surface snapshot', async () => {
    const { bridge, deps, flush, requests, snapshot } = setup()
    const surface = { surface_id: 'mcp:iui:abcd1234', renderer: 'mcp_app', status: 'ready', revision: 1 }

    snapshot('local-1', surface)
    await flush()
    snapshot('local-1', { ...surface, revision: 2 })
    await flush()

    expect(requests.filter(([method]) => method === 'ui.mcp.resource')).toEqual([
      ['ui.mcp.resource', { session_id: 'local-1', surface_id: 'mcp:iui:abcd1234' }]
    ])
    expect(bridge.open).toHaveBeenCalledTimes(1)
    expect(deps.openSession).not.toHaveBeenCalled()
  })

  it('ignores snapshots of other renderers and of app surfaces that are not ready', async () => {
    const { bridge, flush, gateway, snapshot } = setup()

    snapshot('local-1', { surface_id: 'card-1', renderer: 'a2ui', status: 'ready' })
    snapshot('local-1', { surface_id: 'mcp:iui:1', renderer: 'mcp_app', status: 'removed' })
    await flush()

    expect(gateway.request).not.toHaveBeenCalled()
    expect(bridge.open).not.toHaveBeenCalled()
  })

  it('opens the pushed session and its view for "Open on the Mac"', async () => {
    const { bridge, deps, flush, push, requests } = setup()

    push({ session_id: 's1', session_key: 'stored-1', surface_id: 'mcp:weather:abcd1234' })
    await flush()

    expect(deps.openSession).toHaveBeenCalledWith('stored-1')
    expect(requests[0]).toEqual(['ui.mcp.resource', { session_id: 's1', surface_id: 'mcp:weather:abcd1234' }])
    expect(bridge.open).toHaveBeenCalledWith({ surfaceId: 'mcp:weather:abcd1234', html: '<p>app</p>', csp: { connectDomains: [] } })
  })

  it('shows the gateway note and opens no window when the view cannot be displayed', async () => {
    const { bridge, deps, flush, push } = setup(true, { status: 'updated_since', note: 'The app was updated since.', fallback_text: 'x' })

    push({ session_id: 's1', session_key: 'k', surface_id: 'mcp:w:1' })
    await flush()

    expect(deps.note).toHaveBeenCalledWith('The app was updated since.')
    expect(bridge.open).not.toHaveBeenCalled()
  })

  it('forwards what the view posts with its gesture age and posts the decision back unchanged', async () => {
    const { bridge, flush, push, requests, viewMessage } = setup()
    push({ session_id: 's1', session_key: 'k', surface_id: 'mcp:w:1' })
    await flush()

    const message = { jsonrpc: '2.0', id: 1, method: 'ui/initialize', params: {} }
    viewMessage({ viewId: 'mcp:w:1', message, gestureAgeMs: null })
    await flush()

    expect(requests[1]).toEqual(['ui.mcp.message', {
      session_id: 's1', surface_id: 'mcp:w:1', message, gesture_age_ms: null,
      host_context: { theme: 'light', platform: 'desktop', displayMode: 'inline' }
    }])
    expect(bridge.post).toHaveBeenCalledWith('mcp:w:1', { jsonrpc: '2.0', id: 1, result: { protocolVersion: '2026-01-26' } })
  })

  it('forwards what the view posts while it is still opening, in order, once its transport exists', async () => {
    const { bridge, flush, push, requests, viewMessage } = setup()

    let finishOpen: (value: { opened: boolean; viewId: string }) => void = () => {}
    bridge.open.mockImplementationOnce((spec: { surfaceId: string }) => new Promise(resolve => {
      // The view loads and posts its handshake and a notification before open() resolves.
      viewMessage({ viewId: spec.surfaceId, message: { jsonrpc: '2.0', id: 1, method: 'ui/initialize', params: {} }, gestureAgeMs: null })
      viewMessage({ viewId: spec.surfaceId, message: { jsonrpc: '2.0', method: 'ui/notifications/initialized' }, gestureAgeMs: null })
      finishOpen = resolve
    }))
    push({ session_id: 's1', session_key: 'k', surface_id: 'mcp:w:1' })
    await flush()
    expect(requests.filter(([method]) => method === 'ui.mcp.message')).toEqual([])

    finishOpen({ opened: true, viewId: 'mcp:w:1' })
    await flush()

    const forwarded = requests.filter(([method]) => method === 'ui.mcp.message').map(([, params]) => (params?.message as { method: string }).method)
    expect(forwarded).toEqual(['ui/initialize', 'ui/notifications/initialized'])
    expect(bridge.post).toHaveBeenCalledWith('mcp:w:1', { jsonrpc: '2.0', id: 1, result: { protocolVersion: '2026-01-26' } })
  })

  it('ignores a malformed push', async () => {
    const { bridge, flush, gateway, push } = setup()

    push({ session_id: 1, surface_id: null })
    await flush()

    expect(gateway.request).not.toHaveBeenCalled()
    expect(bridge.open).not.toHaveBeenCalled()
  })
})
