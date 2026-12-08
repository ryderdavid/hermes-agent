/**
 * MCP App views in Hermes.app (openspec mcp-apps-host, design M7; tasks 2a.2 and 2a.3). Each view gets:
 *
 * - its own throwaway session, `session.fromPartition('mcp-app:<surface_id>')` with no `persist:` prefix, so
 *   nothing reaches disk and its request listeners are its own; it is wiped when the view closes;
 * - deny-all permission request, check, device and display-media handlers, and no downloads;
 * - `setWebRTCIPHandlingPolicy('disable_non_proxied_udp')` on its webContents;
 * - a fixed proxy (loopback included) to its own filtering proxy, which opens only the declared origins and is
 *   dead when none are declared, and a `webRequest` filter repeating the same list;
 * - our host page with the app in a nested sandboxed frame, a CSP built from the declared domains, navigation,
 *   new windows and webviews locked, and no Node or Electron API in either frame.
 *
 * This module carries messages; it decides nothing about them. A message the view's own frame posts goes to
 * `onViewMessage` with the time since the last real user gesture in the view's window (measured here, from
 * browser-side input events), and whatever the gateway's mediator decided comes back through `post`.
 */
import { BrowserWindow, session as electronSession, type Session, type WebContents } from 'electron'

import { buildFence, type McpAppCspInput, type McpAppFence, urlAllowed, viewCsp } from './mcp-app-csp'
import {
  MCP_APP_FROM_VIEW, MCP_APP_HOST_URL, MCP_APP_SCHEME, MCP_APP_TO_VIEW, MCP_APP_VIEW_URL, serveMcpApp
} from './mcp-app-host-page'
import { type McpAppProxy, startMcpAppProxy } from './mcp-app-proxy'

export interface McpAppViewSpec {
  surfaceId: string
  title?: string
  html: string
  csp?: McpAppCspInput | null
  width?: number
  height?: number
}

export interface McpAppViewOptions {
  /** Built host-page preload (mcp-app-host-preload.ts). */
  preloadPath: string
  onViewMessage: (view: McpAppView, message: unknown, gestureAgeMs: null | number) => void
  onClosed?: (view: McpAppView) => void
  show?: boolean
  devTools?: boolean
  parent?: BrowserWindow | null
}

export interface McpAppView {
  readonly surfaceId: string
  readonly partition: string
  readonly window: BrowserWindow
  readonly session: Session
  readonly proxy: McpAppProxy
  readonly fence: McpAppFence
  post(message: unknown): void
  resize(size: { height?: number; width?: number }): void
  setDisplayMode(mode: string): void
  /** Close the window; resolves once the session is wiped. */
  close(): Promise<void>
  /** Resolves when the view has closed and its session is wiped. */
  readonly closed: Promise<void>
}

const SURFACE_ID_RE = /^[A-Za-z0-9:_.-]{1,128}$/
const GESTURE_INPUTS = new Set(['mouseDown', 'keyDown', 'rawKeyDown', 'touchStart', 'gestureTapDown'])
const MAX_WIDTH = 4096
const MAX_HEIGHT = 8192

export function mcpAppPartition(surfaceId: string): string {
  if (!SURFACE_ID_RE.test(surfaceId)) {
    throw new Error('invalid MCP App surface id')
  }

  return `mcp-app:${surfaceId}`
}

/** Whether a view session may load `url`: its own two documents, local data, or a declared origin. */
export function viewRequestAllowed(fence: McpAppFence, url: string): boolean {
  if (url === MCP_APP_HOST_URL || url === MCP_APP_VIEW_URL) {
    return true
  }

  if (url.startsWith('data:') || url.startsWith('blob:') || url === 'about:blank' || url === 'about:srcdoc') {
    return true
  }

  return urlAllowed(fence, url)
}

async function lockDownSession(ses: Session, fence: McpAppFence, proxy: McpAppProxy, html: string): Promise<void> {
  ses.setPermissionRequestHandler((_contents, _permission, callback) => callback(false))
  ses.setPermissionCheckHandler(() => false)
  ses.setDevicePermissionHandler(() => false)
  ses.setDisplayMediaRequestHandler((_request, callback) => callback({}))
  ses.on('will-download', event => event.preventDefault())
  ses.setSpellCheckerEnabled(false)
  ses.webRequest.onBeforeRequest({ urls: ['<all_urls>'] }, (details, callback) =>
    callback({ cancel: !viewRequestAllowed(fence, details.url) }))

  if (ses.protocol.isProtocolHandled(MCP_APP_SCHEME)) {
    ses.protocol.unhandle(MCP_APP_SCHEME)
  }

  const csp = viewCsp(fence)
  ses.protocol.handle(MCP_APP_SCHEME, request => serveMcpApp(request.url, html, csp))
  // `<-loopback>` removes Chromium's implicit loopback bypass: 127.0.0.1 and localhost go through the proxy too.
  await ses.setProxy({ mode: 'fixed_servers', proxyRules: `127.0.0.1:${proxy.port}`, proxyBypassRules: '<-loopback>' })
  await ses.closeAllConnections()
}

async function wipeSession(ses: Session): Promise<void> {
  ses.webRequest.onBeforeRequest(null)

  if (ses.protocol.isProtocolHandled(MCP_APP_SCHEME)) {
    ses.protocol.unhandle(MCP_APP_SCHEME)
  }

  await Promise.allSettled([
    ses.clearStorageData(),
    ses.clearCache(),
    ses.clearAuthCache(),
    ses.clearHostResolverCache(),
    ses.closeAllConnections()
  ])
}

function frameNavigationAllowed(fence: McpAppFence, url: string, isMainFrame: boolean, parentIsMain: boolean): boolean {
  if (isMainFrame) {
    return url === MCP_APP_HOST_URL
  }

  if (parentIsMain) {
    return url === MCP_APP_VIEW_URL
  }

  // A frame the app makes inside itself: a blank realm, or a declared frame origin.
  return url === 'about:blank' || url === 'about:srcdoc' || fence.frame.length > 0 && urlAllowed(
    { ...fence, network: fence.frame }, url)
}

function lockDownContents(contents: WebContents, fence: McpAppFence): void {
  contents.setWebRTCIPHandlingPolicy('disable_non_proxied_udp')
  contents.setWindowOpenHandler(() => ({ action: 'deny' }))
  contents.on('will-navigate', event => {
    if (event.url !== MCP_APP_HOST_URL) {
      event.preventDefault()
    }
  })
  contents.on('will-frame-navigate', event => {
    const frame = event.frame
    const parentIsMain = Boolean(frame?.parent && frame.parent === contents.mainFrame)

    if (!frameNavigationAllowed(fence, event.url, event.isMainFrame, parentIsMain)) {
      event.preventDefault()
    }
  })
  contents.on('will-redirect', event => event.preventDefault())
  contents.on('will-attach-webview', event => event.preventDefault())
}

/** Open one MCP App view in its own window and throwaway session. */
export async function openMcpAppView(spec: McpAppViewSpec, options: McpAppViewOptions): Promise<McpAppView> {
  const partition = mcpAppPartition(spec.surfaceId)
  const fence = buildFence(spec.csp)
  const ses = electronSession.fromPartition(partition)
  // A partition name is reused across opens of the same surface: start from nothing every time.
  await wipeSession(ses)
  const proxy = await startMcpAppProxy(fence)
  await lockDownSession(ses, fence, proxy, spec.html)

  const window = new BrowserWindow({
    show: options.show ?? true,
    width: Math.min(Math.max(spec.width ?? 720, 240), MAX_WIDTH),
    height: Math.min(Math.max(spec.height ?? 560, 160), MAX_HEIGHT),
    title: spec.title || 'App view',
    parent: options.parent ?? undefined,
    autoHideMenuBar: true,
    webPreferences: {
      session: ses,
      preload: options.preloadPath,
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
      nodeIntegrationInSubFrames: false,
      nodeIntegrationInWorker: false,
      webviewTag: false,
      webSecurity: true,
      allowRunningInsecureContent: false,
      experimentalFeatures: false,
      enableWebSQL: false,
      spellcheck: false,
      navigateOnDragDrop: false,
      safeDialogs: true,
      disableDialogs: true,
      autoplayPolicy: 'document-user-activation-required',
      // `<link rel=dns-prefetch>` resolves in the network service past the proxy; no response header turns it
      // off, only the renderer's Blink setting does.
      additionalArguments: ['--blink-settings=dnsPrefetchingEnabled=false'],
      devTools: options.devTools ?? false
    }
  })

  const contents = window.webContents
  lockDownContents(contents, fence)

  // The app's frame is cross-origin and sandboxed, so Chromium runs it out of process with its own input
  // widget, and the browser routes a real click or key press in it straight there. 'input-event' watches only
  // the host page's widget and never sees those; 'before-mouse-event' and 'before-input-event' come from the
  // WebContents delegate, which every widget in this window reports to. All three fire in the browser process
  // for input the OS (or DevTools) delivered, never for events script makes, so the view cannot fake a
  // gesture. The window holds nothing but this view, so any real press in it is a gesture in the view.
  let lastGestureAt: null | number = null

  const noteGesture = (type: string) => {
    if (GESTURE_INPUTS.has(type)) {
      lastGestureAt = Date.now()
    }
  }

  contents.on('input-event', (_event, input) => noteGesture(input.type))
  contents.on('before-mouse-event', (_event, mouse) => noteGesture(mouse.type))
  contents.on('before-input-event', (_event, input) => noteGesture(input.type))

  let resolveClosed: () => void

  const closed = new Promise<void>(resolve => {
    resolveClosed = resolve
  })

  const view: McpAppView = {
    surfaceId: spec.surfaceId,
    partition,
    window,
    session: ses,
    proxy,
    fence,
    closed,
    post: message => {
      if (!contents.isDestroyed()) {
        contents.send(MCP_APP_TO_VIEW, message)
      }
    },
    resize: ({ width, height }) => {
      if (window.isDestroyed() || window.isFullScreen()) {
        return
      }

      const [currentWidth, currentHeight] = window.getContentSize()
      window.setContentSize(
        Math.min(Math.max(Math.round(width ?? currentWidth), 240), MAX_WIDTH),
        Math.min(Math.max(Math.round(height ?? currentHeight), 160), MAX_HEIGHT))
    },
    setDisplayMode: mode => {
      if (!window.isDestroyed() && (mode === 'fullscreen' || mode === 'inline')) {
        window.setFullScreen(mode === 'fullscreen')
      }
    },
    close: async () => {
      if (!window.isDestroyed()) {
        window.close()
      }

      await closed
    }
  }

  // Only the host page's own main frame may speak for the view (the app's frame has no preload at all).
  contents.ipc.on(MCP_APP_FROM_VIEW, (event, message) => {
    if (event.senderFrame !== contents.mainFrame) {
      return
    }

    options.onViewMessage(view, message, lastGestureAt === null ? null : Date.now() - lastGestureAt)
  })

  window.once('closed', () => {
    void (async () => {
      await wipeSession(ses)
      await proxy.close()
      resolveClosed()
      options.onClosed?.(view)
    })()
  })

  try {
    await window.loadURL(MCP_APP_HOST_URL)
  } catch (error) {
    if (!window.isDestroyed()) {
      window.destroy()
    }

    await closed
    throw error
  }

  return view
}
