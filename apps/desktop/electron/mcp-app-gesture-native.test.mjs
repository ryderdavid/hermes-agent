// Gesture age of an MCP App view in Hermes.app (openspec mcp-apps-host; the mediator allows ui/message only
// within a few seconds of a real user gesture in the view). Real Electron and the real view host. Run:
// `pnpm run test:mcp-app-gesture`. In CI it runs under xvfb in e2e-desktop.yml.
//
// The app's document runs in a nested sandboxed frame from another origin, so Chromium gives it its own
// process and its own input widget: a real click or key press is routed by the browser straight to that
// widget, past the host page's. DevTools `Input.dispatch*` takes the same route (hit test for the mouse,
// the focused widget for keys); `webContents.sendInputEvent` does not (it feeds the host page's widget only,
// and the view frame never sees it), so it cannot stand in for a real click here.
//
// 1. Script in the view calling click() and dispatchEvent() on itself: the view's handlers run, untrusted, and
//    every message carries no gesture age.
// 2. A routed click on the view's button: the view's handler sees a trusted click, and its message carries a
//    fresh gesture age.
// 3. A routed key press into the focused view frame, in a fresh view: a fresh gesture age.
import assert from 'node:assert/strict'
import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

import { app } from 'electron'

const here = dirname(fileURLToPath(import.meta.url))
const runtimeDir = mkdtempSync(join(tmpdir(), 'hermes-mcp-app-gesture-'))
app.setPath('userData', runtimeDir)
app.setPath('sessionData', runtimeDir)
const watchdog = setTimeout(() => {
  console.error('MCP App gesture test exceeded 90 seconds')
  app.exit(1)
}, 90_000)

const VIEW_HTML = `<!doctype html>
<html><body style="margin:0">
<button id="go" style="position:absolute;left:0;top:0;width:320px;height:200px">Send</button>
<script>
  var send = function (method, params) { parent.postMessage({ jsonrpc: '2.0', method: method, params: params }, '*'); };
  document.getElementById('go').addEventListener('click', function (event) {
    send('ui/message', { role: 'user', content: { type: 'text', text: 'clicked' }, trusted: event.isTrusted });
  });
  addEventListener('keydown', function (event) {
    send('ui/message', { role: 'user', content: { type: 'text', text: 'key' }, trusted: event.isTrusted });
  });
  addEventListener('message', function (event) {
    if (event.source !== parent || !event.data || event.data.method !== 'test/synthetic') return;
    var button = document.getElementById('go');
    button.click();
    button.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    button.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    dispatchEvent(new KeyboardEvent('keydown', { key: 'a', bubbles: true }));
  });
  send('test/ready', {});
</script>
</body></html>`

// Same bundling as the hostile-page gate: the host as the app ships it.
async function bundleHost(outDir) {
  const { build } = await import('esbuild')
  const common = { bundle: true, platform: 'node', target: 'node20', external: ['electron'], logLevel: 'silent' }
  await build({ ...common, format: 'esm', outfile: join(outDir, 'mcp-app-host.mjs'),
    stdin: { contents: "export * from './mcp-app-host'\n", resolveDir: here, loader: 'ts' } })
  await build({ ...common, entryPoints: [join(here, 'mcp-app-host-preload.ts')], format: 'cjs',
    outfile: join(outDir, 'mcp-app-host-preload.js') })
  return { host: await import(pathToFileURL(join(outDir, 'mcp-app-host.mjs')).href),
    preloadPath: join(outDir, 'mcp-app-host-preload.js') }
}

const pause = ms => new Promise(resolve => setTimeout(resolve, ms))

async function waitFor(predicate, ms, what) {
  const deadline = Date.now() + ms

  while (!predicate()) {
    if (Date.now() > deadline) {
      throw new Error(`${what} timed out`)
    }

    await pause(25)
  }
}

async function openView(host, preloadPath, name) {
  const messages = []
  const view = await host.openMcpAppView({ surfaceId: `mcp:gesture:${name}${Date.now()}`, html: VIEW_HTML, csp: null },
    { preloadPath, show: false, onViewMessage: (_view, message, gestureAgeMs) => messages.push({ message, gestureAgeMs }) })
  await waitFor(() => messages.some(entry => entry.message?.method === 'test/ready'), 20_000, `${name}: view ready`)
  const contents = view.window.webContents
  const main = contents.mainFrame
  const frame = main.frames[0]
  contents.debugger.attach('1.3')
  const input = (method, params) => contents.debugger.sendCommand(method, params)
  return { view, messages, contents, input, outOfProcess: Boolean(frame) && frame.osProcessId !== main.osProcessId }
}

const uiMessages = (messages, text) => messages.filter(entry =>
  entry.message?.method === 'ui/message' && entry.message.params?.content?.text === text)

async function run() {
  const { host, preloadPath } = await bundleHost(join(runtimeDir, 'bundle'))
  const summary = { electron: process.versions.electron, failures: [] }
  const check = (condition, message) => { if (!condition) summary.failures.push(message) }

  // 1 and 2: script-made events, then a routed click, in one view.
  const a = await openView(host, preloadPath, 'click')
  summary.view_frame_out_of_process = a.outOfProcess
  a.view.post({ jsonrpc: '2.0', method: 'test/synthetic' })
  await waitFor(() => uiMessages(a.messages, 'key').length >= 1, 5000, 'synthetic events')
  await pause(300)
  const synthetic = [...uiMessages(a.messages, 'clicked'), ...uiMessages(a.messages, 'key')]
  summary.synthetic = synthetic.map(entry => ({ trusted: entry.message.params.trusted, gestureAgeMs: entry.gestureAgeMs }))
  check(synthetic.length >= 3, 'synthetic: the view\'s own click()/dispatchEvent() did not run its handlers')
  check(synthetic.every(entry => entry.message.params.trusted === false), 'synthetic: a script-made event was trusted')
  check(synthetic.every(entry => entry.gestureAgeMs === null), 'synthetic: a script-made event counted as a gesture')

  const before = uiMessages(a.messages, 'clicked').length
  for (const type of ['mousePressed', 'mouseReleased']) {
    await a.input('Input.dispatchMouseEvent', { type, x: 60, y: 60, button: 'left', clickCount: 1 })
  }
  await waitFor(() => uiMessages(a.messages, 'clicked').length > before, 5000, 'routed click')
  const clicked = uiMessages(a.messages, 'clicked').at(-1)
  summary.click = { trusted: clicked.message.params.trusted, gestureAgeMs: clicked.gestureAgeMs }
  check(clicked.message.params.trusted === true, 'click: the routed click did not reach the view frame as a real click')
  check(typeof clicked.gestureAgeMs === 'number' && clicked.gestureAgeMs >= 0 && clicked.gestureAgeMs < 5000,
    'click: a real click inside the view frame gave no fresh gesture age')
  a.contents.debugger.detach()
  await a.view.close()

  // 3: a key press into the focused view frame, in a view nobody has clicked. A native key code keeps
  // DevTools from marking the event browser-skipped, so it takes the path of a real key press.
  const b = await openView(host, preloadPath, 'key')
  await b.contents.mainFrame.frames[0]?.executeJavaScript('window.focus()')
  check(uiMessages(b.messages, 'key').length === 0, 'key: the view reported a key before any input')
  for (const type of ['rawKeyDown', 'keyUp']) {
    await b.input('Input.dispatchKeyEvent', { type, key: 'b', code: 'KeyB', windowsVirtualKeyCode: 66,
      nativeVirtualKeyCode: process.platform === 'darwin' ? 11 : 66 })
  }
  await waitFor(() => uiMessages(b.messages, 'key').length > 0, 5000, 'routed key')
  const keyed = uiMessages(b.messages, 'key').at(-1)
  summary.key = { trusted: keyed.message.params.trusted, gestureAgeMs: keyed.gestureAgeMs }
  check(keyed.message.params.trusted === true, 'key: the key press did not reach the view frame as a real key')
  check(typeof keyed.gestureAgeMs === 'number' && keyed.gestureAgeMs >= 0 && keyed.gestureAgeMs < 5000,
    'key: a real key press inside the view frame gave no fresh gesture age')
  b.contents.debugger.detach()
  await b.view.close()

  console.log(JSON.stringify(summary, null, 2))
  assert.deepEqual(summary.failures, [], 'MCP App gesture test failed')
}

// Closing a view must not quit the app before the next step.
app.on('window-all-closed', () => {})
app.whenReady().then(run).then(() => {
  clearTimeout(watchdog)
  console.log('MCP App gesture test: passed')
  app.exit(0)
}, error => {
  clearTimeout(watchdog)
  console.error(error)
  app.exit(1)
})
