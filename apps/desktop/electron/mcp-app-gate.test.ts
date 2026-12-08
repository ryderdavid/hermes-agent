import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { describe, expect, it } from 'vitest'

import { MCP_APP_GATE, mcpAppsEnabled } from './mcp-app-gate'

describe('MCP App hostile-page gate', () => {
  it('records a pass for the Electron this app pins (rerun test:mcp-app-hostile -- --record after an upgrade)', () => {
    const pinned = JSON.parse(readFileSync(join(import.meta.dirname, '..', 'package.json'), 'utf8')).devDependencies.electron

    expect(MCP_APP_GATE).toEqual({ electron: pinned, hostilePage: 'passed' })
  })

  it('turns MCP Apps on only for the recorded Electron', () => {
    expect(mcpAppsEnabled(MCP_APP_GATE.electron)).toBe(MCP_APP_GATE.hostilePage === 'passed')
    expect(mcpAppsEnabled('0.0.0')).toBe(false)
    expect(mcpAppsEnabled(undefined)).toBe(false)
  })
})
