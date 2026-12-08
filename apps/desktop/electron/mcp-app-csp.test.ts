import { describe, expect, it } from 'vitest'

import { buildFence, hostPortAllowed, parseOrigin, urlAllowed, viewCsp } from './mcp-app-csp'

describe('MCP App network fence', () => {
  it('reads only plain origins and drops everything else', () => {
    expect(parseOrigin('https://api.example.com')).toEqual({ scheme: 'https', host: 'api.example.com', wildcard: false, port: 443 })
    expect(parseOrigin('wss://*.example.com:8443/')).toEqual({ scheme: 'wss', host: 'example.com', wildcard: true, port: 8443 })

    for (const bad of ["'self'", '*', 'https://*', 'https://*.com', 'example.com', 'https://a.example/path',
      'ftp://example.com', 'https://a.example; script-src *', 'https://a.example:99999', 42, null]) {
      expect(parseOrigin(bad)).toBeNull()
    }
  })

  it('allows a URL only when scheme, host and port match a declared origin', () => {
    const fence = buildFence({ connectDomains: ['https://api.example.com', 'wss://*.live.example'], resourceDomains: ['https://cdn.example'] })

    expect(urlAllowed(fence, 'https://api.example.com/v1')).toBe(true)
    expect(urlAllowed(fence, 'wss://eu.live.example/socket')).toBe(true)
    expect(urlAllowed(fence, 'https://cdn.example/app.js')).toBe(true)
    expect(urlAllowed(fence, 'http://api.example.com/v1')).toBe(false)
    expect(urlAllowed(fence, 'https://api.example.com:8443/')).toBe(false)
    expect(urlAllowed(fence, 'https://evil.api.example.com/')).toBe(false)
    expect(urlAllowed(fence, 'wss://live.example/')).toBe(false)
    expect(urlAllowed(fence, 'https://127.0.0.1/')).toBe(false)
    expect(urlAllowed(fence, 'file:///etc/hosts')).toBe(false)
  })

  it('opens a proxy tunnel only to a declared host and port', () => {
    const fence = buildFence({ connectDomains: ['https://api.example.com', 'http://plain.example:8080'] })

    expect(hostPortAllowed(fence, 'api.example.com', 443)).toBe(true)
    expect(hostPortAllowed(fence, 'api.example.com', 80)).toBe(false)
    expect(hostPortAllowed(fence, 'plain.example', 8080, 'http')).toBe(true)
    expect(hostPortAllowed(fence, 'api.example.com', 443, 'http')).toBe(false)
    expect(hostPortAllowed(buildFence(null), 'api.example.com', 443)).toBe(false)
  })

  it('uses the MCP Apps restrictive default when nothing is declared', () => {
    const csp = viewCsp(buildFence(undefined))

    expect(csp).toContain("default-src 'none'")
    expect(csp).toContain("script-src 'unsafe-inline'")
    expect(csp).toContain("connect-src 'none'")
    expect(csp).toContain("frame-src 'none'")
    expect(csp).toContain("form-action 'none'")
    expect(csp).toContain("object-src 'none'")
    expect(csp).not.toContain('unsafe-eval')
  })

  it('widens only the directive each list names', () => {
    const csp = viewCsp(buildFence({ connectDomains: ['https://api.example.com'], resourceDomains: ['https://cdn.example'],
      frameDomains: ['https://embed.example'], baseUriDomains: ['https://base.example'] }))

    expect(csp).toContain('connect-src https://api.example.com;')
    expect(csp).toContain("script-src 'unsafe-inline' https://cdn.example;")
    expect(csp).toContain('frame-src https://embed.example;')
    expect(csp).toContain('base-uri https://base.example;')
    expect(csp).not.toMatch(/connect-src[^;]*cdn\.example/)
  })
})
