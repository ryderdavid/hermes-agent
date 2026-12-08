/**
 * The host page of an MCP App view in Hermes.app (openspec mcp-apps-host, design M7 and genUI D16): our own
 * page, served from memory to the view's throwaway session, holding the app's document in a nested sandboxed
 * frame. Its only job is relay: a message whose source is exactly the view's own frame goes to main (and from
 * there, unchanged, to the gateway's mediator); a message from main goes into that frame. A message from a
 * frame nested inside the view, or from anywhere else, is dropped.
 *
 * The view frame is sandboxed with scripts and forms only: an opaque origin (no storage, no access to this
 * page), no popups, no top navigation, no downloads.
 */
import { createHash } from 'node:crypto'

export const MCP_APP_SCHEME = 'hermes-mcp-app'
export const MCP_APP_HOST_URL = `${MCP_APP_SCHEME}://host/`
export const MCP_APP_VIEW_URL = `${MCP_APP_SCHEME}://view/`

/** IPC channels between the host page's preload and main (scoped to the view's own webContents). */
export const MCP_APP_FROM_VIEW = 'hermes:mcp-app-view:from-view'
export const MCP_APP_TO_VIEW = 'hermes:mcp-app-view:to-view'

export const MCP_APP_VIEW_SANDBOX = 'allow-scripts allow-forms'

const DENIED_FEATURES = ['camera', 'microphone', 'geolocation', 'clipboard-read', 'clipboard-write', 'display-capture',
  'usb', 'serial', 'hid', 'bluetooth', 'midi', 'payment', 'publickey-credentials-get', 'screen-wake-lock']

const HOST_SCRIPT = `(function () {
  'use strict';
  var frame = document.getElementById('view');
  var host = window.hermesMcpHost;
  if (!frame || !host) return;
  window.addEventListener('message', function (event) {
    // Only the view's own frame: never a frame nested inside it, never this page or another window.
    if (!frame.contentWindow || event.source !== frame.contentWindow) return;
    host.send(event.data);
  });
  host.onMessage(function (message) {
    if (frame.contentWindow) frame.contentWindow.postMessage(message, '*');
  });
})();`

const HOST_HTML = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>html,body{margin:0;height:100%;overflow:hidden;background:transparent}iframe{display:block;border:0;width:100%;height:100%}</style>
</head>
<body>
<iframe id="view" title="App view" sandbox="${MCP_APP_VIEW_SANDBOX}" referrerpolicy="no-referrer" allow="${DENIED_FEATURES.map(f => `${f} 'none'`).join('; ')}" src="${MCP_APP_VIEW_URL}"></iframe>
<script>${HOST_SCRIPT}</script>
</body>
</html>`

const scriptHash = createHash('sha256').update(HOST_SCRIPT, 'utf8').digest('base64')

/** The host page's own policy: its one inline script, the view frame, nothing else. */
export const MCP_APP_HOST_CSP = [
  "default-src 'none'",
  `script-src 'sha256-${scriptHash}'`,
  "style-src 'unsafe-inline'",
  `frame-src ${MCP_APP_SCHEME}:`,
  "base-uri 'none'",
  "form-action 'none'",
  "object-src 'none'"
].join('; ')

const PERMISSIONS_POLICY = DENIED_FEATURES.map(feature => `${feature}=()`).join(', ')

function headers(csp: string): Record<string, string> {
  return {
    'content-type': 'text/html; charset=utf-8',
    'content-security-policy': csp,
    'permissions-policy': PERMISSIONS_POLICY,
    'cache-control': 'no-store',
    'referrer-policy': 'no-referrer',
    'x-content-type-options': 'nosniff',
    // DNS prefetch resolves names in the network service directly, past the session's proxy: off for good.
    'x-dns-prefetch-control': 'off'
  }
}

/** What the view session's protocol handler serves: the host page, the app document, or nothing. */
export function serveMcpApp(url: string, html: string, viewCsp: string): Response {
  if (url === MCP_APP_HOST_URL) {
    return new Response(HOST_HTML, { status: 200, headers: headers(MCP_APP_HOST_CSP) })
  }

  if (url === MCP_APP_VIEW_URL) {
    return new Response(html, { status: 200, headers: headers(viewCsp) })
  }

  return new Response(null, { status: 404 })
}
