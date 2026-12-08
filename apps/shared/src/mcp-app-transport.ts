/**
 * The host side of an MCP App view as a thin transport (openspec mcp-apps-host, design M8; docs/ui-surfaces.md
 * §14a). A host forwards every JSON-RPC message its view posts to the gateway's mediator (`ui.mcp.message`)
 * with the view's surface id and the time since its last real user gesture, then applies the decision exactly
 * as given: post `reply`, then the `apply` step. Every rule (tool visibility, consent, the gesture window, the
 * context cap, link schemes, audit) lives in the gateway; nothing here decides anything.
 *
 * The caller has already checked the message came from the view's own frame. Used by the Electron host
 * (`apps/desktop`) now and by a dashboard proxy frame later.
 */

/** The renderer name and version a host advertises (`client.capabilities.surfaces.renderers`). */
export const MCP_APP_RENDERER = 'mcp_app'
export const MCP_APP_RENDERER_VERSION = '1'
/** `surfaces.capabilities` entry of a desktop host that takes `ui.mcp.desktop_open` pushes (design M9). */
export const MCP_DESKTOP_HOST_CAPABILITY = 'ui.mcp.desktop_host'
/** The gateway event that asks a desktop host to open a session and one of its app views. */
export const MCP_DESKTOP_OPEN_EVENT = 'ui.mcp.desktop_open'

/** The `surfaces` advertisement of a desktop host: every server's views (no `servers` list). */
export function mcpAppDesktopSurfaces(): Record<string, unknown> {
  return {
    schema: 1,
    renderers: { [MCP_APP_RENDERER]: { versions: [MCP_APP_RENDERER_VERSION] } },
    capabilities: [MCP_DESKTOP_HOST_CAPABILITY]
  }
}

/** `ui.mcp.message` result: the mediator's decision. */
export interface McpAppDecision {
  decision: string
  reason?: null | string
  reply?: unknown
  apply?: unknown
}

/** What the transport needs from the host: deliver to the view, and carry out the applied steps. */
export interface McpAppViewPort {
  /** Post one JSON-RPC message into the view's frame. */
  post(message: unknown): void
  openLink(url: string): void
  resize(size: { height?: number; width?: number }): void
  displayMode(mode: string): void
}

export type McpAppGatewayRequest = (method: 'ui.mcp.message', params: Record<string, unknown>) => Promise<McpAppDecision>

export interface McpAppTransportOptions {
  request: McpAppGatewayRequest
  port: McpAppViewPort
  sessionId: string
  surfaceId: string
  profile?: null | string
  /** The host's context (theme, size, display mode, locale, platform) sent with every message. */
  hostContext?: () => Record<string, unknown> | null
}

const TEARDOWN_TIMEOUT_MS = 1_500

type Pending = { resolve: () => void; timer: ReturnType<typeof setTimeout> }

const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

/** One view's transport. */
export class McpAppTransport {
  private readonly options: McpAppTransportOptions
  private readonly pending = new Map<string, Pending>()
  private nextHostId = 0
  private closed = false

  constructor(options: McpAppTransportOptions) {
    this.options = options
  }

  /** A message the view posted, already checked to come from its own frame; `gestureAgeMs` is null with no gesture yet. */
  async forward(message: unknown, gestureAgeMs: null | number): Promise<void> {
    if (this.closed) {
      return
    }

    // A response to a request this host sent (teardown) is the host's own correlation, not a view message.
    if (isObject(message) && typeof message.id === 'string' && !('method' in message) && this.pending.has(message.id)) {
      this.settle(message.id)

      return
    }

    const { profile, sessionId, surfaceId } = this.options
    let decision: McpAppDecision

    try {
      decision = await this.options.request('ui.mcp.message', {
        session_id: sessionId,
        surface_id: surfaceId,
        ...(profile ? { profile } : {}),
        message,
        gesture_age_ms: gestureAgeMs,
        host_context: this.options.hostContext?.() ?? null
      })
    } catch {
      // The gateway did not answer: a view request must not wait forever. Not a decision about the request.
      if (isObject(message) && 'method' in message && (typeof message.id === 'string' || typeof message.id === 'number')) {
        this.post({ jsonrpc: '2.0', id: message.id, error: { code: -32603, message: 'Host unavailable' } })
      }

      return
    }

    this.apply(decision)
  }

  /** Apply a decision unchanged: the reply first, then the step. */
  apply(decision: McpAppDecision | null | undefined): void {
    if (this.closed || !isObject(decision)) {
      return
    }

    if (decision.reply !== null && decision.reply !== undefined) {
      this.post(decision.reply)
    }

    const step = decision.apply

    if (!isObject(step)) {
      return
    }

    const { port } = this.options

    switch (step.kind) {
      case 'deliver':
        if (Array.isArray(step.messages)) {
          step.messages.forEach(message => this.post(message))
        }

        break

      case 'open_link':
        if (typeof step.url === 'string') {
          port.openLink(step.url)
        }

        break

      case 'resize':
        port.resize({
          ...(typeof step.width === 'number' ? { width: step.width } : {}),
          ...(typeof step.height === 'number' ? { height: step.height } : {})
        })

        break

      case 'display_mode':
        if (typeof step.mode === 'string') {
          port.displayMode(step.mode)
        }

        break
    }
  }

  /** Tell the view its host context changed (theme, size, display mode). */
  notifyHostContext(context: Record<string, unknown>): void {
    this.post({ jsonrpc: '2.0', method: 'ui/notifications/host-context-changed', params: context })
  }

  /** Tell the view it is about to be closed and wait briefly for its answer; the transport is closed after. */
  async teardown(reason = 'closed'): Promise<void> {
    if (this.closed) {
      return
    }

    const id = `hermes-host-${++this.nextHostId}`

    await new Promise<void>(resolve => {
      const timer = setTimeout(() => this.settle(id), TEARDOWN_TIMEOUT_MS)
      this.pending.set(id, { resolve, timer })
      this.post({ jsonrpc: '2.0', id, method: 'ui/resource-teardown', params: { reason } })
    })
    this.closed = true
  }

  /** Stop forwarding and applying; later messages are ignored. */
  close(): void {
    this.closed = true
    this.pending.forEach((_pending, id) => this.settle(id))
  }

  private settle(id: string): void {
    const entry = this.pending.get(id)

    if (entry) {
      this.pending.delete(id)
      clearTimeout(entry.timer)
      entry.resolve()
    }
  }

  private post(message: unknown): void {
    if (!this.closed) {
      this.options.port.post(message)
    }
  }
}
