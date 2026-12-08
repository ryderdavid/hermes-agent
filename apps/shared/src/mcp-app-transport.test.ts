import { describe, expect, it, vi } from 'vitest'

import { type McpAppDecision, mcpAppDesktopSurfaces, McpAppTransport, type McpAppViewPort } from './mcp-app-transport.js'

function setup(decision: McpAppDecision | Error) {
  const posted: unknown[] = []

  const port: McpAppViewPort & { calls: unknown[][] } = {
    calls: [],
    post: message => posted.push(message),
    openLink: url => port.calls.push(['openLink', url]),
    resize: size => port.calls.push(['resize', size]),
    displayMode: mode => port.calls.push(['displayMode', mode])
  }

  const request = vi.fn(async () => {
    if (decision instanceof Error) {
      throw decision
    }

    return decision
  })

  const transport = new McpAppTransport({
    request,
    port,
    sessionId: 's1',
    surfaceId: 'mcp:weather:abcd1234',
    hostContext: () => ({ theme: 'dark', platform: 'desktop' })
  })

  return { port, posted, request, transport }
}

describe('McpAppTransport', () => {
  it('forwards the view message unchanged with its surface and gesture age', async () => {
    const { request, transport } = setup({ decision: 'allowed', reply: null, apply: null })
    const message = { jsonrpc: '2.0', id: 7, method: 'ui/message', params: { content: [{ type: 'text', text: 'hi' }] } }

    await transport.forward(message, 1200)

    expect(request).toHaveBeenCalledWith('ui.mcp.message', {
      session_id: 's1',
      surface_id: 'mcp:weather:abcd1234',
      message,
      gesture_age_ms: 1200,
      host_context: { theme: 'dark', platform: 'desktop' }
    })
  })

  it('posts the reply exactly as the mediator gave it, then delivers each message in order', async () => {
    const reply = { jsonrpc: '2.0', id: 1, result: { protocolVersion: '2026-01-26' } }
    const messages = [{ method: 'ui/notifications/tool-input' }, { method: 'ui/notifications/tool-result' }]
    const { posted, transport } = setup({ decision: 'allowed', reply, apply: { kind: 'deliver', messages } })

    await transport.forward({ jsonrpc: '2.0', method: 'ui/notifications/initialized' }, null)

    expect(posted).toEqual([reply, ...messages])
  })

  it('carries out open_link, resize and display_mode only when the decision says so', async () => {
    for (const [apply, call] of [
      [{ kind: 'open_link', url: 'https://example.com/' }, ['openLink', 'https://example.com/']],
      [{ kind: 'resize', width: 300, height: 200 }, ['resize', { width: 300, height: 200 }]],
      [{ kind: 'display_mode', mode: 'fullscreen' }, ['displayMode', 'fullscreen']]
    ] as const) {
      const { port, transport } = setup({ decision: 'allowed', reply: null, apply })
      await transport.forward({ jsonrpc: '2.0', id: 1, method: 'x' }, 0)
      expect(port.calls).toEqual([call])
    }
  })

  it('posts a refusal unchanged and takes no step of its own', async () => {
    const reply = { jsonrpc: '2.0', id: 3, error: { code: -32000, message: 'no', data: { reason: 'no_gesture' } } }
    const { port, posted, transport } = setup({ decision: 'refused', reason: 'no_gesture', reply, apply: null })

    await transport.forward({ jsonrpc: '2.0', id: 3, method: 'ui/open-link', params: { url: 'https://x' } }, null)

    expect(posted).toEqual([reply])
    expect(port.calls).toEqual([])
  })

  it('posts nothing for a dropped message', async () => {
    const { port, posted, transport } = setup({ decision: 'dropped', reason: 'malformed', reply: null, apply: null })

    await transport.forward('not json-rpc', null)

    expect(posted).toEqual([])
    expect(port.calls).toEqual([])
  })

  it('answers a view request with an internal error when the gateway cannot be reached', async () => {
    const { posted, transport } = setup(new Error('closed'))

    await transport.forward({ jsonrpc: '2.0', id: 9, method: 'tools/call', params: { name: 't' } }, 0)
    await transport.forward({ jsonrpc: '2.0', method: 'ui/notifications/size-changed' }, 0)

    expect(posted).toEqual([{ jsonrpc: '2.0', id: 9, error: { code: -32603, message: 'Host unavailable' } }])
  })

  it('sends teardown, consumes the view answer itself, and stops after', async () => {
    const { posted, request, transport } = setup({ decision: 'allowed', reply: { late: true }, apply: null })
    const done = transport.teardown('closed')
    const sent = posted[0] as { id: string; method: string }

    expect(sent.method).toBe('ui/resource-teardown')
    await transport.forward({ jsonrpc: '2.0', id: sent.id, result: {} }, null)
    await done
    expect(request).not.toHaveBeenCalled()

    await transport.forward({ jsonrpc: '2.0', id: 2, method: 'ping' }, null)
    expect(request).not.toHaveBeenCalled()
    expect(posted).toHaveLength(1)
  })

  it('advertises a desktop host for every server', () => {
    expect(mcpAppDesktopSurfaces()).toEqual({
      schema: 1,
      renderers: { mcp_app: { versions: ['1'] } },
      capabilities: ['ui.mcp.desktop_host']
    })
  })
})
