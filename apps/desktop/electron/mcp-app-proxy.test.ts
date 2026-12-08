import { once } from 'node:events'
import { createServer, request } from 'node:http'
import { connect } from 'node:net'

import { afterEach, describe, expect, it } from 'vitest'

import { buildFence } from './mcp-app-csp'
import { type McpAppProxy, startMcpAppProxy } from './mcp-app-proxy'

const closers: Array<() => Promise<unknown> | void> = []

afterEach(async () => {
  while (closers.length) {
    await closers.pop()!()
  }
})

async function upstream() {
  const hits: string[] = []

  const server = createServer((req, res) => {
    hits.push(req.url ?? '')
    res.end('upstream')
  })

  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  closers.push(() => new Promise(resolve => server.close(resolve)))

  return { hits, port: (server.address() as { port: number }).port }
}

async function proxyFor(domains: string[]): Promise<McpAppProxy> {
  const proxy = await startMcpAppProxy(buildFence({ connectDomains: domains }))
  closers.push(() => proxy.close())

  return proxy
}

function viaProxy(proxy: McpAppProxy, url: string): Promise<{ body: string; status: number }> {
  return new Promise((resolve, reject) => {
    const req = request({ host: '127.0.0.1', port: proxy.port, path: url, headers: { host: new URL(url).host } }, res => {
      let body = ''
      res.on('data', chunk => (body += chunk))
      res.on('end', () => resolve({ status: res.statusCode ?? 0, body }))
    })

    req.on('error', reject)
    req.end()
  })
}

function tunnel(proxy: McpAppProxy, target: string): Promise<string> {
  return new Promise(resolve => {
    const socket = connect(proxy.port, '127.0.0.1', () => socket.write(`CONNECT ${target} HTTP/1.1\r\nHost: ${target}\r\n\r\n`))
    socket.once('data', data => {
      resolve(data.toString().split('\r\n')[0])
      socket.destroy()
    })
    socket.on('error', () => resolve('error'))
  })
}

describe('MCP App filtering proxy', () => {
  it('is dead when nothing is declared: every request and tunnel is refused and nothing upstream is reached', async () => {
    const server = await upstream()
    const proxy = await proxyFor([])

    expect((await viaProxy(proxy, `http://127.0.0.1:${server.port}/x`)).status).toBe(403)
    expect(await tunnel(proxy, `127.0.0.1:${server.port}`)).toBe('HTTP/1.1 403 Forbidden')
    expect(server.hits).toEqual([])
    expect(proxy.decisions.every(decision => !decision.allowed)).toBe(true)
  })

  it('forwards a declared http origin and refuses another port on the same host', async () => {
    const server = await upstream()
    const other = await upstream()
    const proxy = await proxyFor([`http://127.0.0.1:${server.port}`])

    expect(await viaProxy(proxy, `http://127.0.0.1:${server.port}/ok`)).toEqual({ status: 200, body: 'upstream' })
    expect((await viaProxy(proxy, `http://127.0.0.1:${other.port}/no`)).status).toBe(403)
    expect(server.hits).toEqual(['/ok'])
    expect(other.hits).toEqual([])
  })

  it('tunnels only to a declared host and port', async () => {
    const server = await upstream()
    const proxy = await proxyFor([`https://127.0.0.1:${server.port}`])

    expect(await tunnel(proxy, `127.0.0.1:${server.port}`)).toBe('HTTP/1.1 200 Connection Established')
    expect(await tunnel(proxy, `127.0.0.1:${server.port + 1}`)).toBe('HTTP/1.1 403 Forbidden')
  })

  it('refuses an undeclared name without resolving it', async () => {
    const proxy = await proxyFor(['https://api.example.com'])
    const started = Date.now()

    // A name that cannot resolve: a lookup would fail slowly or differently; the refusal is immediate.
    expect(await tunnel(proxy, 'never-resolved.invalid:443')).toBe('HTTP/1.1 403 Forbidden')
    expect((await viaProxy(proxy, 'http://never-resolved.invalid/')).status).toBe(403)
    expect(Date.now() - started).toBeLessThan(1000)
    expect(proxy.decisions.map(d => [d.kind, d.host, d.allowed])).toEqual([
      ['connect', 'never-resolved.invalid', false], ['http', 'never-resolved.invalid', false]
    ])
  })
})
