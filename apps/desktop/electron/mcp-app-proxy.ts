/**
 * The filtering proxy one MCP App view session is fixed to (openspec mcp-apps-host, design M7). `webRequest`
 * never sees preconnect sockets or DNS prefetch, so the view's session sends all of its traffic here instead
 * (`session.setProxy`, loopback included). A request to anything the app did not declare is answered 403
 * without a DNS lookup or an upstream connection; with nothing declared the proxy is dead: it never opens an
 * upstream at all. Only the decision (host, port, allowed) is recorded, never a payload.
 */
import { createServer, request as httpRequest, type IncomingMessage, type Server, type ServerResponse } from 'node:http'
import { connect, type Socket } from 'node:net'

import { hostPortAllowed, type McpAppFence } from './mcp-app-csp'

export interface McpAppProxyDecision {
  kind: 'connect' | 'http' | 'upgrade'
  host: string
  port: number
  allowed: boolean
}

export interface McpAppProxy {
  port: number
  /** Every decision so far, oldest first (bounded). */
  decisions: McpAppProxyDecision[]
  close(): Promise<void>
}

const MAX_DECISIONS = 500
const REFUSAL = 'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'

function splitHostPort(authority: string, fallbackPort: number): { host: string; port: number } | null {
  const match = /^(\[[0-9a-f:.]+\]|[^:[\]]+)(?::(\d{1,5}))?$/i.exec(authority)

  if (!match) {
    return null
  }

  const port = match[2] ? Number(match[2]) : fallbackPort

  return port >= 1 && port <= 65535 ? { host: match[1].replace(/^\[|\]$/g, ''), port } : null
}

export async function startMcpAppProxy(fence: McpAppFence): Promise<McpAppProxy> {
  const decisions: McpAppProxyDecision[] = []
  const sockets = new Set<Socket>()

  const record = (decision: McpAppProxyDecision) => {
    decisions.push(decision)

    if (decisions.length > MAX_DECISIONS) {
      decisions.shift()
    }

    return decision.allowed
  }

  const server: Server = createServer((req: IncomingMessage, res: ServerResponse) => {
    let target: URL | null = null

    try {
      target = req.url ? new URL(req.url) : null
    } catch {
      target = null
    }

    const port = target ? Number(target.port || 80) : 0
    const host = target?.hostname ?? ''

    const allowed = record({ kind: 'http', host, port,
      allowed: target?.protocol === 'http:' && hostPortAllowed(fence, host, port, 'http') })

    if (!allowed) {
      res.writeHead(403, { 'content-length': '0', connection: 'close' }).end()

      return
    }

    const headers = { ...req.headers }
    delete headers['proxy-connection']
    delete headers['proxy-authorization']

    const upstream = httpRequest({ host, port, method: req.method,
      path: `${target!.pathname}${target!.search}`, headers }, response => {
      res.writeHead(response.statusCode ?? 502, response.headers)
      response.pipe(res)
    })

    upstream.on('error', () => res.writeHead(502, { 'content-length': '0' }).end())
    req.pipe(upstream)
  })

  server.on('connection', socket => {
    sockets.add(socket)
    socket.on('close', () => sockets.delete(socket))
  })

  // CONNECT carries https, wss and (from Chromium) ws: the tunnel opens only to a declared host and port.
  server.on('connect', (req: IncomingMessage, client: Socket, head: Buffer) => {
    const target = splitHostPort(req.url ?? '', 443)

    const allowed = record({ kind: 'connect', host: target?.host ?? '', port: target?.port ?? 0,
      allowed: target !== null && hostPortAllowed(fence, target.host, target.port) })

    if (!target || !allowed) {
      client.end(REFUSAL)

      return
    }

    const upstream = connect(target.port, target.host, () => {
      client.write('HTTP/1.1 200 Connection Established\r\n\r\n')

      if (head.length) {
        upstream.write(head)
      }

      upstream.pipe(client)
      client.pipe(upstream)
    })

    upstream.on('error', () => client.destroy())
    client.on('error', () => upstream.destroy())
  })

  // A plain-HTTP upgrade through a proxy is not how Chromium sends WebSockets; refuse it outright.
  server.on('upgrade', (req: IncomingMessage, client: Socket) => {
    record({ kind: 'upgrade', host: '', port: 0, allowed: false })
    client.end(REFUSAL)
  })

  server.on('clientError', (_error, socket) => socket.destroy())

  await new Promise<void>((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => resolve())
  })

  const address = server.address()
  const port = typeof address === 'object' && address ? address.port : 0

  return {
    port,
    decisions,
    close: () => new Promise<void>(resolve => {
      sockets.forEach(socket => socket.destroy())
      server.close(() => resolve())
    })
  }
}
