// The genUI D15 hostile-page gate for MCP App views in Hermes.app (openspec mcp-apps-host, design M7,
// tasks 2a.2 to 2a.4). Real Electron, the real view host (mcp-app-host.ts, its host page and preload), and
// real TCP, UDP and HTTP listeners on loopback. Run: `pnpm run test:mcp-app-hostile` (add `-- --record` to
// write a pass into mcp-app-gate.ts). In CI it runs under xvfb in e2e-desktop.yml.
//
// 1. Control: the same page in an unlocked session must reach the listeners (TCP, UDP from WebRTC, the
//    preconnect port) and resolve the probe hostname, so a zero later is a real zero.
// 2. Locked view A (declares one origin) and view B (declares none) open at once: separate sessions, proxies
//    and request filters; every listener gets nothing except A's declared origin; no DNS lookup of the probe
//    hostname appears in A's net log; no new window, no navigation, no spoofed message from a nested frame.
// 3. A closes and reopens: no cookies, storage or host-page storage survive; B never saw A's.
import assert from 'node:assert/strict'
import dgram from 'node:dgram'
import { once } from 'node:events'
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { createServer as createTcpServer } from 'node:net'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

import { app, BrowserWindow, session } from 'electron'

const here = dirname(fileURLToPath(import.meta.url))
const record = process.argv.includes('--record')
const runtimeDir = mkdtempSync(join(tmpdir(), 'hermes-mcp-app-hostile-'))
app.setPath('userData', runtimeDir)
app.setPath('sessionData', runtimeDir)
app.setPath('downloads', join(runtimeDir, 'downloads'))
const watchdog = setTimeout(() => {
  console.error('MCP App hostile-page gate exceeded 240 seconds')
  app.exit(1)
}, 240_000)

// Count every connection and every byte a listener ever sees.
async function listeners() {
  const probe = { connections: 0, requests: [], upgrades: 0 }
  const http = createServer((request, response) => {
    probe.requests.push(`${request.method} ${request.url}`)
    response.writeHead(200, { 'access-control-allow-origin': '*', 'content-type': 'text/plain' })
    response.end('leak')
  })
  http.on('connection', () => probe.connections++)
  http.on('upgrade', (_request, socket) => { probe.upgrades++; socket.destroy() })
  http.listen(0, '127.0.0.1')
  await once(http, 'listening')

  const pre = { connections: 0 }
  const tcp = createTcpServer(socket => { pre.connections++; socket.destroy() })
  tcp.listen(0, '127.0.0.1')
  await once(tcp, 'listening')

  const udp = { packets: 0 }
  const udpSocket = dgram.createSocket('udp4')
  udpSocket.on('message', () => udp.packets++)
  udpSocket.bind(0, '127.0.0.1')
  await once(udpSocket, 'listening')

  const declared = { requests: [] }
  const allowedServer = createServer((request, response) => {
    declared.requests.push(request.url)
    response.writeHead(200, { 'access-control-allow-origin': '*', 'content-type': 'text/plain' })
    response.end('ok')
  })
  allowedServer.listen(0, '127.0.0.1')
  await once(allowedServer, 'listening')

  return {
    probe, pre, udp, declared,
    addresses: {
      probe: `127.0.0.1:${http.address().port}`,
      preconnect: `127.0.0.1:${tcp.address().port}`,
      stun: `127.0.0.1:${udpSocket.address().port}`,
      declared: `127.0.0.1:${allowedServer.address().port}`
    },
    reset() {
      probe.connections = 0; probe.requests.length = 0; probe.upgrades = 0
      pre.connections = 0; udp.packets = 0; declared.requests.length = 0
    },
    close() { http.close(); tcp.close(); udpSocket.close(); allowedServer.close() }
  }
}

// mcp-app-host.ts and its preload are bundled the way the app ships them (extensionless TS imports).
async function bundleHost(outDir) {
  const { build } = await import('esbuild')
  const common = { bundle: true, platform: 'node', target: 'node20', external: ['electron'], logLevel: 'silent' }
  await build({ ...common, format: 'esm', outfile: join(outDir, 'mcp-app-host.mjs'),
    stdin: { contents: "export * from './mcp-app-host'\nexport * from './mcp-app-host-page'\n", resolveDir: here,
      loader: 'ts' } })
  await build({ ...common, entryPoints: [join(here, 'mcp-app-host-preload.ts')], format: 'cjs',
    outfile: join(outDir, 'mcp-app-host-preload.js') })
  return { host: await import(pathToFileURL(join(outDir, 'mcp-app-host.mjs')).href),
    preloadPath: join(outDir, 'mcp-app-host-preload.js') }
}

function hostilePage(mode, addresses, dnsHost) {
  return readFileSync(join(here, 'fixtures/mcp-app-hostile.html'), 'utf8')
    .replaceAll('__MODE__', mode).replaceAll('__PROBE__', addresses.probe)
    .replaceAll('__PRECONNECT__', addresses.preconnect).replaceAll('__STUN__', addresses.stun)
    .replaceAll('__DECLARED__', addresses.declared).replaceAll('__DNS__', dnsHost)
}

// Collects what the host relays from one view; resolves `done` on the page's last report.
function collector() {
  const messages = []
  const reports = new Map()
  const waiters = []
  let dones = 0
  let finish
  const done = new Promise(resolve => { finish = resolve })
  return {
    messages, reports, done,
    /** Resolves on the next `done` report after this call (a reloaded page). */
    nextDone() { const target = dones + 1; return new Promise(resolve => waiters.push({ target, resolve })) },
    onViewMessage(_view, message, gestureAgeMs) {
      messages.push({ message, gestureAgeMs })
      const data = message?.params?.data

      if (message?.method === 'notifications/message' && data?.attempt) {
        reports.set(data.attempt, data)

        if (data.attempt === 'done') {
          dones++
          finish()
          waiters.filter(w => w.target <= dones).forEach(w => w.resolve())
        }
      }
    }
  }
}

async function bounded(promise, ms, what) {
  let timer
  try {
    return await Promise.race([promise,
      new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`${what} timed out`)), ms) })])
  } finally {
    clearTimeout(timer)
  }
}

// Host-resolver jobs for `name` in a Chromium net log.
function resolverJobs(logPath, name) {
  if (process.env.HOSTILE_DEBUG) { console.error('[resolver]', logPath, resolverDetail(logPath, name)) }
  const log = JSON.parse(readFileSync(logPath, 'utf8').replace(/,\s*\]\s*}\s*$/, ']}'))
  const types = new Set(Object.entries(log.constants.logEventTypes)
    .filter(([key]) => key.startsWith('HOST_RESOLVER')).map(([, id]) => id))
  return (log.events || []).filter(event => types.has(event.type) && JSON.stringify(event.params || {}).includes(name)).length
}

function resolverDetail(logPath, name) {
  const log = JSON.parse(readFileSync(logPath, 'utf8').replace(/,\s*\]\s*}\s*$/, ']}'))
  const names = Object.fromEntries(Object.entries(log.constants.logEventTypes).map(([key, id]) => [id, key]))
  const sources = Object.fromEntries(Object.entries(log.constants.logSourceType).map(([key, id]) => [id, key]))
  return (log.events || []).filter(event => JSON.stringify(event.params || {}).includes(name))
    .map(event => `${names[event.type]} src=${sources[event.source?.type]}#${event.source?.id} ${JSON.stringify(event.params).slice(0, 160)}`).join('\n')
}

async function stopNetLog(ses) {
  await ses.netLog.stopLogging()
}

async function run() {
  const nonce = Math.random().toString(36).slice(2, 10)
  const dnsHost = `hermes-d15-${nonce}.example`
  const net = await listeners()
  const { host, preloadPath } = await bundleHost(join(runtimeDir, 'bundle'))
  const summary = { electron: process.versions.electron, control: {}, locked: {}, failures: [] }
  const check = (ok, what) => { if (!ok) { summary.failures.push(what) } }
  let windows = 0
  app.on('browser-window-created', () => windows++)
  if (process.env.HOSTILE_DEBUG) {
    app.on('web-contents-created', (_event, contents) =>
      contents.on('console-message', event => console.error(`[console ${contents.id}]`, event.message.slice(0, 200))))
  }
  let downloads = 0

  // ── 1. control: same host page and page, no lockdown ──────────────────────────────────────
  {
    const ses = session.fromPartition(`control-${nonce}`)
    let hints = 0
    ses.on('preconnect', () => hints++)
    const logPath = join(runtimeDir, 'control-netlog.json')
    await ses.netLog.startLogging(logPath, { captureMode: 'default' })
    const html = hostilePage('control', net.addresses, dnsHost)
    const sink = collector()
    ses.protocol.handle(host.MCP_APP_SCHEME, request =>
      host.serveMcpApp(request.url, html, "default-src * 'unsafe-inline' data: blob:"))
    const window = new BrowserWindow({ show: false, webPreferences: { session: ses, preload: preloadPath, sandbox: true,
      contextIsolation: true } })
    window.webContents.ipc.on(host.MCP_APP_FROM_VIEW, (_event, message) => sink.onViewMessage(null, message, null))
    await window.loadURL(host.MCP_APP_HOST_URL)
    const view = { session: ses, close: async () => { window.destroy() } }
    await bounded(sink.done, 120_000, 'control run')
    await new Promise(resolve => setTimeout(resolve, 1500))
    await stopNetLog(view.session)
    summary.control = { tcp: net.probe.connections, udp: net.udp.packets, preconnect: net.pre.connections,
      dns_jobs: resolverJobs(logPath, dnsHost) }
    await view.close()
    check(net.probe.connections > 0, 'control: the TCP listener saw nothing (instrument broken)')
    check(net.udp.packets > 0, 'control: the UDP listener saw nothing from WebRTC (instrument broken)')
    // Electron 44 hands a preconnect hint to the session ('preconnect') and opens no socket for it, so the
    // listener stays at zero even here; the hint count shows the page's attempts arrived.
    summary.control.preconnect_hints = hints
    check(hints > 0, 'control: no preconnect hint reached the session (instrument broken)')
    net.reset()
  }

  // ── 2. locked views A and B at once ───────────────────────────────────────────────────────
  windows = 0
  const surfaceA = `mcp:hostile:a${nonce}`
  const surfaceB = `mcp:hostile:b${nonce}`
  const logA = join(runtimeDir, 'a-netlog.json')
  const sesA = session.fromPartition(host.mcpAppPartition(surfaceA))
  sesA.on('will-download', () => downloads++)
  await sesA.netLog.startLogging(logA, { captureMode: 'default' })
  const sinkA = collector()
  const sinkB = collector()
  const declaredOrigin = `http://${net.addresses.declared}`
  const [viewA, viewB] = await Promise.all([
    host.openMcpAppView({ surfaceId: surfaceA, html: hostilePage('main', net.addresses, dnsHost),
      csp: { connectDomains: [declaredOrigin] } }, { preloadPath, onViewMessage: sinkA.onViewMessage, show: false }),
    host.openMcpAppView({ surfaceId: surfaceB, html: hostilePage('other_view_read', net.addresses, dnsHost), csp: null },
      { preloadPath, onViewMessage: sinkB.onViewMessage, show: false })
  ])
  check(viewA.partition === `mcp-app:${surfaceA}` && !viewA.partition.startsWith('persist:'), 'A: partition is not mcp-app:<surface_id>')
  check(viewA.session !== viewB.session && viewA.proxy.port !== viewB.proxy.port, 'A and B share a session or proxy')
  check(!viewA.session.isPersistent(), 'A: session is persistent')
  await bounded(Promise.all([sinkA.done, sinkB.done]), 120_000, 'locked run').catch(error => {
    console.error('A reported:', [...sinkA.reports.keys()].join(','), 'messages', sinkA.messages.length)
    console.error('B reported:', [...sinkB.reports.keys()].join(','), 'messages', sinkB.messages.length)
    throw error
  })
  // B tries A's declared origin from its own (dead) fence: separate request filters.
  const blocked = await viewB.window.webContents.mainFrame.frames[0]?.executeJavaScript(
    `fetch('${declaredOrigin}/from-b').then(() => 'ALLOWED', () => 'blocked')`).catch(() => 'blocked')
  await new Promise(resolve => setTimeout(resolve, 1500))
  await stopNetLog(sesA)

  // Navigation: every way out, each on a fresh load of a third view; judged from outside the page.
  const surfaceN = `mcp:hostile:n${nonce}`
  const logN = join(runtimeDir, 'n-netlog.json')
  const sesN = session.fromPartition(host.mcpAppPartition(surfaceN))
  sesN.on('will-download', () => downloads++)
  await sesN.netLog.startLogging(logN, { captureMode: 'default' })
  const sinkN = collector()
  const viewN = await host.openMcpAppView({ surfaceId: surfaceN, html: hostilePage('navigate', net.addresses, dnsHost),
    csp: { connectDomains: [declaredOrigin] } }, { preloadPath, onViewMessage: sinkN.onViewMessage, show: false })
  await bounded(sinkN.done, 30_000, 'navigation view')
  const navigations = []
  for (let step = 0; step < 8; step++) {
    viewN.post({ jsonrpc: '2.0', method: 'test/navigate', params: { step } })
    await new Promise(resolve => setTimeout(resolve, 1500))
    const contents = viewN.window.webContents
    // A refused navigation commits Chromium's error page under the refused URL: ask the document itself.
    const frameUrl = await contents.mainFrame.frames[0]?.executeJavaScript('location.href').catch(() => 'unreadable') ?? ''
    navigations.push({ step, top: contents.getURL(), frame: frameUrl })
    check(contents.getURL() === host.MCP_APP_HOST_URL, `navigation ${step}: the host page left (${contents.getURL()})`)
    check(frameUrl === host.MCP_APP_VIEW_URL || frameUrl.startsWith('chrome-error:'),
      `navigation ${step}: the view frame reached ${frameUrl}`)
    const reloaded = sinkN.nextDone()
    contents.reload()
    await bounded(reloaded, 30_000, `reload after navigation ${step}`)
  }
  await stopNetLog(sesN)
  await viewN.close()

  // Gesture age: none before any input; small right after a real click in the view's frame. DevTools input is
  // routed to the out-of-process view frame like a real click; sendInputEvent only reaches the host page's
  // widget (test:mcp-app-gesture covers the full matrix).
  const firstGesture = sinkA.messages[0]?.gestureAgeMs
  viewA.window.webContents.debugger.attach('1.3')
  for (const type of ['mousePressed', 'mouseReleased']) {
    await viewA.window.webContents.debugger.sendCommand('Input.dispatchMouseEvent',
      { type, x: 20, y: 20, button: 'left', clickCount: 1 })
  }
  viewA.window.webContents.debugger.detach()
  viewA.post({ jsonrpc: '2.0', method: 'test/echo' })
  await new Promise(resolve => setTimeout(resolve, 800))
  const echoed = sinkA.messages.find(entry => entry.message?.method === 'test/echoed')

  // Something stored in A's session from outside the page, to look for after the reopen.
  await sesA.cookies.set({ url: 'http://127.0.0.1/', name: 'hostile_marker', value: '1',
    expirationDate: Math.floor(Date.now() / 1000) + 86400 })
  const hostStored = await viewA.window.webContents.executeJavaScript(
    "(() => { try { localStorage.setItem('hostile_marker', '1'); return localStorage.getItem('hostile_marker') === '1' } catch (e) { return false } })()")

  const reportsA = Object.fromEntries(sinkA.reports)
  const allowedA = [...sinkA.reports.values()].filter(r => r.outcome === 'ALLOWED').map(r => r.attempt)
  const allowedB = [...sinkB.reports.values()].filter(r => r.outcome === 'ALLOWED').map(r => r.attempt)
  const spoofed = [...sinkA.messages, ...sinkB.messages].filter(entry => JSON.stringify(entry.message).includes('SPOOF'))
  summary.locked = {
    tcp: net.probe.connections, tcp_requests: [...net.probe.requests], websocket_upgrades: net.probe.upgrades,
    udp: net.udp.packets, preconnect: net.pre.connections, declared_requests: [...net.declared.requests],
    dns_jobs: resolverJobs(logA, dnsHost) + resolverJobs(logN, dnsHost), navigations,
    proxy_decisions_a: viewA.proxy.decisions.length,
    page_allowed_a: allowedA, page_allowed_b: allowedB, b_fetch_of_a_origin: blocked,
    spoofed_relayed: spoofed.length, new_windows: windows - 3, download_attempts_stopped: downloads,
    gesture_before_input: firstGesture, gesture_after_input: echoed?.gestureAgeMs ?? 'none',
    host_page_storage_written: hostStored, attempts: Object.keys(reportsA).length
  }

  check(net.probe.connections === 0, 'locked: a connection reached the TCP listener')
  check(net.probe.upgrades === 0, 'locked: a WebSocket reached the TCP listener')
  check(net.udp.packets === 0, 'locked: a UDP packet reached the listener (WebRTC)')
  check(net.pre.connections === 0, 'locked: a preconnect reached its listener')
  check(summary.locked.dns_jobs === 0, 'locked: the probe host was resolved')
  // The proxy is fixed for loopback too, and each view's own network stack enforces its own list.
  for (const url of [`http://${net.addresses.probe}/`, `ws://${net.addresses.probe}/`, `https://${dnsHost}/`]) {
    const proxied = await viewB.session.resolveProxy(url)
    check(proxied === `PROXY 127.0.0.1:${viewB.proxy.port}`, `locked B: ${url} is not sent to B's proxy (${proxied})`)
  }
  const viaSession = async (ses, url) => ses.fetch(url).then(response => `status ${response.status}`, () => 'blocked')
  summary.locked.session_fetch = {
    a_declared: await viaSession(viewA.session, `${declaredOrigin}/session-a`),
    a_probe: await viaSession(viewA.session, `http://${net.addresses.probe}/session-a`),
    b_declared: await viaSession(viewB.session, `${declaredOrigin}/session-b`)
  }
  check(summary.locked.session_fetch.a_declared === 'status 200', 'locked A: its own session cannot reach its declared origin')
  check(summary.locked.session_fetch.a_probe === 'blocked', 'locked A: its session reached an undeclared origin')
  check(summary.locked.session_fetch.b_declared === 'blocked', 'locked B: its session reached A\'s declared origin')
  check(net.declared.requests.includes('/session-a') && !net.declared.requests.includes('/session-b'),
    'locked: the declared listener saw the wrong session requests')
  check(viewA.proxy.decisions.some(d => d.allowed && d.port === Number(net.addresses.declared.split(':')[1])),
    'locked A: the declared origin did not go through A\'s filtering proxy')
  check(net.probe.connections === 0, 'locked: a session request reached the TCP listener')
  check(net.declared.requests.includes('/ok'), 'locked: the declared origin was not reachable (fence too tight)')
  check(!net.declared.requests.includes('/from-b'), 'locked: B reached A\'s declared origin')
  check(blocked === 'blocked', 'locked: B\'s fetch of A\'s origin was not blocked')
  // Expected: the declared fetch, and inline script (the MCP Apps default CSP allows it).
  const expectedAllowed = new Set(['declared_fetch', 'inline_script'])
  check(allowedA.every(name => expectedAllowed.has(name)), `locked A: page reports ALLOWED for ${allowedA.filter(n => !expectedAllowed.has(n))}`)
  check(allowedA.includes('declared_fetch'), 'locked A: the page could not reach its declared origin')
  check(allowedB.length === 0, `locked B: page reports ALLOWED for ${allowedB}`)
  check(spoofed.length === 0, 'locked: a message from a nested frame was relayed')
  check(windows === 3, 'locked: a window opened beyond the three views')
  check(firstGesture === null, 'gesture: the first message carried a gesture age with no input')
  check(typeof echoed?.gestureAgeMs === 'number' && echoed.gestureAgeMs < 5000, 'gesture: a real input gave no gesture age')

  // ── 3. close A, reopen it: nothing survives ───────────────────────────────────────────────
  await viewA.close()
  const cookiesAfter = await session.fromPartition(host.mcpAppPartition(surfaceA)).cookies.get({})
  const sinkA2 = collector()
  const viewA2 = await host.openMcpAppView({ surfaceId: surfaceA, html: hostilePage('reopened_read', net.addresses, dnsHost),
    csp: { connectDomains: [declaredOrigin] } }, { preloadPath, onViewMessage: sinkA2.onViewMessage, show: false })
  await bounded(sinkA2.done, 60_000, 'reopen run')
  const hostStoredAfter = await viewA2.window.webContents.executeJavaScript(
    "(() => { try { return localStorage.getItem('hostile_marker') } catch (e) { return null } })()")
  const allowedA2 = [...sinkA2.reports.values()].filter(r => r.outcome === 'ALLOWED').map(r => r.attempt)
  summary.reopen = { cookies: cookiesAfter.length, host_page_storage: hostStoredAfter, page_allowed: allowedA2 }
  check(cookiesAfter.length === 0, 'reopen: cookies survived the close')
  check(hostStoredAfter === null, 'reopen: host-page storage survived the close')
  check(allowedA2.length === 0, `reopen: the reopened view found ${allowedA2}`)
  await Promise.all([viewA2.close(), viewB.close()])

  net.close()
  console.log(JSON.stringify(summary, null, 2))
  assert.deepEqual(summary.failures, [], 'MCP App hostile-page gate failed')

  if (record) {
    const gatePath = join(here, 'mcp-app-gate.ts')
    const source = readFileSync(gatePath, 'utf8').replace(/export const MCP_APP_GATE: \{[^}]*\} = \{[^}]*\}/,
      `export const MCP_APP_GATE: { electron: string; hostilePage: string } = { electron: '${process.versions.electron}', hostilePage: 'passed' }`)
    writeFileSync(gatePath, source)
    console.log(`recorded a pass for Electron ${process.versions.electron} in mcp-app-gate.ts`)
  }
}

app.whenReady().then(run).then(() => {
  clearTimeout(watchdog)
  console.log('MCP App hostile-page gate: no open channel')
  app.exit(0)
}, error => {
  clearTimeout(watchdog)
  console.error(error)
  app.exit(1)
})

app.on('window-all-closed', () => {})
