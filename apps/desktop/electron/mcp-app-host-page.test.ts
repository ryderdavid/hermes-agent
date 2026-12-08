import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { describe, expect, it } from 'vitest'

import {
  MCP_APP_FROM_VIEW, MCP_APP_HOST_CSP, MCP_APP_HOST_URL, MCP_APP_TO_VIEW, MCP_APP_VIEW_SANDBOX, MCP_APP_VIEW_URL, serveMcpApp
} from './mcp-app-host-page'

describe('MCP App host page', () => {
  it('serves the host page and the app document, each with its own policy, and nothing else', async () => {
    const host = serveMcpApp(MCP_APP_HOST_URL, '<p>app</p>', "default-src 'none'")
    const view = serveMcpApp(MCP_APP_VIEW_URL, '<p>app</p>', "default-src 'none'")

    expect(host.headers.get('content-security-policy')).toBe(MCP_APP_HOST_CSP)
    expect(view.headers.get('content-security-policy')).toBe("default-src 'none'")
    expect(await view.text()).toBe('<p>app</p>')
    expect(serveMcpApp(`${MCP_APP_VIEW_URL}other`, 'x', '').status).toBe(404)
    expect(serveMcpApp('https://example.com/', 'x', '').status).toBe(404)
  })

  it('runs only its own script, and frames the app sandboxed without same-origin, popups or top navigation', async () => {
    const html = await serveMcpApp(MCP_APP_HOST_URL, '', '').text()
    const script = /<script>([\s\S]*)<\/script>/.exec(html)![1]
    const hash = createHash('sha256').update(script, 'utf8').digest('base64')

    expect(MCP_APP_HOST_CSP).toContain(`script-src 'sha256-${hash}'`)
    expect(html).toContain(`sandbox="${MCP_APP_VIEW_SANDBOX}"`)
    expect(MCP_APP_VIEW_SANDBOX.split(' ').sort()).toEqual(['allow-forms', 'allow-scripts'])
    // The relay checks the sender is exactly the view's own frame.
    expect(script).toContain('event.source !== frame.contentWindow')
  })

  it('shares its IPC channel names with the sandboxed preload, which cannot import them', () => {
    const preload = readFileSync(join(import.meta.dirname, 'mcp-app-host-preload.ts'), 'utf8')

    expect(preload).toContain(`'${MCP_APP_FROM_VIEW}'`)
    expect(preload).toContain(`'${MCP_APP_TO_VIEW}'`)
    expect(preload).not.toMatch(/from '\.\//)
  })
})
