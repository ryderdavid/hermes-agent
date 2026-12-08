import { EventEmitter } from 'node:events'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { describe, expect, it, vi } from 'vitest'

import type { McpAppView, McpAppViewOptions } from './mcp-app-host'
import { MCP_APP_IPC, registerMcpAppIpc } from './mcp-app-host-ipc'

function fakeIpc() {
  const handlers = new Map<string, (...args: unknown[]) => unknown>()

  return {
    handlers,
    ipcMain: {
      handle: (channel: string, fn: (...args: unknown[]) => unknown) => handlers.set(channel, fn),
      on: (channel: string, fn: (...args: unknown[]) => unknown) => handlers.set(channel, fn)
    }
  }
}

function fakeSender() {
  const emitter = new EventEmitter()
  const sent: unknown[][] = []

  return Object.assign(emitter, { sent, isDestroyed: () => false, send: (...args: unknown[]) => sent.push(args) })
}

function setup(enabled = true) {
  const { handlers, ipcMain } = fakeIpc()
  let options: McpAppViewOptions | null = null
  const view = { post: vi.fn(), resize: vi.fn(), setDisplayMode: vi.fn(), close: vi.fn(async () => {}), window: { focus: vi.fn() } }

  const openView = vi.fn(async (_spec, opts: McpAppViewOptions) => {
    options = opts

    return view as unknown as McpAppView
  })

  registerMcpAppIpc({ ipcMain: ipcMain as never, enabled: () => enabled, openView, preloadPath: '/p.js', devTools: false })

  return { handlers, openView, view, options: () => options! }
}

describe('MCP App IPC', () => {
  it('holds no policy: no view method, tool, gesture window or link scheme appears in it', () => {
    const source = readFileSync(join(import.meta.dirname, 'mcp-app-host-ipc.ts'), 'utf8').replace(/\/\*\*[\s\S]*?\*\//g, '')

    for (const token of ['tools/call', 'ui/message', 'ui/open-link', 'ui/initialize', 'visibility', 'approv', '5000',
      'gesture_age', 'https:', 'mailto', '.method', 'decision']) {
      expect(source).not.toContain(token)
    }
  })

  it('opens nothing while the hostile-page gate is closed', async () => {
    const { handlers, openView } = setup(false)
    const result = await handlers.get(MCP_APP_IPC.open)!({ sender: fakeSender() }, { surfaceId: 's1', html: '<p>' })

    expect(result).toEqual({ opened: false, reason: 'disabled' })
    expect(openView).not.toHaveBeenCalled()
  })

  it('carries a view message to the renderer that opened it, with its gesture age, unchanged', async () => {
    const { handlers, options } = setup()
    const owner = fakeSender()
    const message = { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'x' } }

    expect(await handlers.get(MCP_APP_IPC.open)!({ sender: owner }, { surfaceId: 's1', html: '<p>' }))
      .toEqual({ opened: true, viewId: 's1' })
    options().onViewMessage(null as never, message, 1234)

    expect(owner.sent).toEqual([[MCP_APP_IPC.viewMessage, { viewId: 's1', message, gestureAgeMs: 1234 }]])
  })

  it('lets only the owning renderer post to, resize or close a view', async () => {
    const { handlers, view } = setup()
    const owner = fakeSender()
    const stranger = fakeSender()
    await handlers.get(MCP_APP_IPC.open)!({ sender: owner }, { surfaceId: 's1', html: '<p>' })

    handlers.get(MCP_APP_IPC.post)!({ sender: stranger }, 's1', { forged: true })
    handlers.get(MCP_APP_IPC.resize)!({ sender: stranger }, 's1', { width: 10 })
    expect(await handlers.get(MCP_APP_IPC.close)!({ sender: stranger }, 's1')).toEqual({ closed: false })
    expect(view.post).not.toHaveBeenCalled()
    expect(view.resize).not.toHaveBeenCalled()

    handlers.get(MCP_APP_IPC.post)!({ sender: owner }, 's1', { reply: 1 })
    expect(view.post).toHaveBeenCalledWith({ reply: 1 })
    expect(await handlers.get(MCP_APP_IPC.close)!({ sender: owner }, 's1')).toEqual({ closed: true })
  })

  it('focuses the open view of a surface instead of opening a second one', async () => {
    const { handlers, openView, view } = setup()
    const owner = fakeSender()
    await handlers.get(MCP_APP_IPC.open)!({ sender: owner }, { surfaceId: 's1', html: '<p>' })

    expect(await handlers.get(MCP_APP_IPC.open)!({ sender: owner }, { surfaceId: 's1', html: '<p>' }))
      .toEqual({ opened: true, viewId: 's1', existing: true })
    expect(openView).toHaveBeenCalledTimes(1)
    expect(view.window.focus).toHaveBeenCalled()
  })
})
