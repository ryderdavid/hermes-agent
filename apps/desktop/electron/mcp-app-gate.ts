/**
 * The gate on MCP Apps in Hermes.app (openspec mcp-apps-host, design M7, task 2a.4): MCP App views are on only
 * in a build whose Electron passed the genUI D15 hostile-page test with no open channel. The test
 * (`pnpm run test:mcp-app-hostile -- --record`) writes the Electron version it passed on below; an Electron
 * upgrade therefore turns MCP Apps off until the test passes again on the new version, and
 * mcp-app-gate.test.ts fails while the pinned Electron and the recorded one differ. A failing run never records.
 */

/** Written by electron/mcp-app-hostile-native.test.mjs on a passing run; edit only by rerunning it. */
export const MCP_APP_GATE: { electron: string; hostilePage: string } = { electron: '44.9.3', hostilePage: 'passed' }

/** Whether MCP App views may be hosted by this Electron (`process.versions.electron`). */
export function mcpAppsEnabled(electronVersion: string | undefined = process.versions.electron): boolean {
  return MCP_APP_GATE.hostilePage === 'passed' && typeof electronVersion === 'string' && electronVersion === MCP_APP_GATE.electron
}
