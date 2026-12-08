/**
 * The network fence of one MCP App view in Hermes.app, built from the `csp` the gateway returned with the view
 * document (`ui.mcp.resource`; openspec mcp-apps-host, design M7). The same declared origins feed three
 * enforcement points: the view document's Content-Security-Policy, the view session's filtering proxy, and its
 * `webRequest` filter. Nothing here chooses what an app may reach; it only encodes what was declared, and an
 * entry that is not a plain origin is left out (which can only take access away).
 */

/** The declared lists, as the gateway passes them (MCP Apps `_meta.ui.csp`). */
export interface McpAppCspInput {
  connectDomains?: unknown
  resourceDomains?: unknown
  frameDomains?: unknown
  baseUriDomains?: unknown
}

/** One declared origin: scheme, host (a leading `*.` matches any subdomain) and port. */
export interface McpAppOrigin {
  scheme: 'http' | 'https' | 'ws' | 'wss'
  host: string
  wildcard: boolean
  port: number
}

export interface McpAppFence {
  connect: McpAppOrigin[]
  resource: McpAppOrigin[]
  frame: McpAppOrigin[]
  baseUri: McpAppOrigin[]
  /** Every origin the view's network may reach at all (proxy and request filter). */
  network: McpAppOrigin[]
}

const DEFAULT_PORT = { http: 80, https: 443, ws: 80, wss: 443 } as const
const ORIGIN_RE = /^(https?|wss?):\/\/(\*\.)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*)(?::(\d{1,5}))?\/?$/
const MAX_ORIGINS = 32

/** A declared entry as an origin, or null when it is anything else (a path, a keyword, a bare host, a wildcard TLD). */
export function parseOrigin(raw: unknown): McpAppOrigin | null {
  if (typeof raw !== 'string' || raw.length > 260) {
    return null
  }

  const match = ORIGIN_RE.exec(raw.trim().toLowerCase())

  if (!match) {
    return null
  }

  const scheme = match[1] as McpAppOrigin['scheme']
  const wildcard = Boolean(match[2])
  const host = match[3]
  const port = match[4] ? Number(match[4]) : DEFAULT_PORT[scheme]

  // `*.com` would declare a whole TLD; a wildcard needs at least two labels under it.
  if ((wildcard && !host.includes('.')) || port < 1 || port > 65535) {
    return null
  }

  return { scheme, host, wildcard, port }
}

function origins(value: unknown): McpAppOrigin[] {
  if (!Array.isArray(value)) {
    return []
  }

  return value.slice(0, MAX_ORIGINS).map(parseOrigin).filter((origin): origin is McpAppOrigin => origin !== null)
}

export function buildFence(csp: McpAppCspInput | null | undefined): McpAppFence {
  const input = csp && typeof csp === 'object' ? csp : {}
  const connect = origins(input.connectDomains)
  const resource = origins(input.resourceDomains)
  const frame = origins(input.frameDomains)
  const baseUri = origins(input.baseUriDomains)

  return { connect, resource, frame, baseUri, network: [...connect, ...resource, ...frame] }
}

function hostMatches(origin: McpAppOrigin, host: string): boolean {
  const name = host.toLowerCase().replace(/^\[|\]$/g, '')

  return origin.wildcard ? name.endsWith(`.${origin.host}`) : name === origin.host
}

/** Whether a full URL is within the declared network (the `webRequest` filter). */
export function urlAllowed(fence: McpAppFence, url: string): boolean {
  let parsed: URL

  try {
    parsed = new URL(url)
  } catch {
    return false
  }

  const scheme = parsed.protocol.slice(0, -1)

  if (!(scheme in DEFAULT_PORT)) {
    return false
  }

  const port = parsed.port ? Number(parsed.port) : DEFAULT_PORT[scheme as McpAppOrigin['scheme']]

  return fence.network.some(origin => origin.scheme === scheme && origin.port === port && hostMatches(origin, parsed.hostname))
}

/** Whether a proxy may open `host:port` (a CONNECT tunnel, or a plain `http` request when `scheme` is set). */
export function hostPortAllowed(fence: McpAppFence, host: string, port: number, scheme?: 'http'): boolean {
  return fence.network.some(origin =>
    origin.port === port && hostMatches(origin, host) && (scheme ? origin.scheme === 'http' : true))
}

function source(origin: McpAppOrigin): string {
  const port = origin.port === DEFAULT_PORT[origin.scheme] ? '' : `:${origin.port}`

  return `${origin.scheme}://${origin.wildcard ? '*.' : ''}${origin.host}${port}`
}

function list(values: McpAppOrigin[], fallback: string): string {
  return values.length ? values.map(source).join(' ') : fallback
}

/**
 * The view document's Content-Security-Policy. Without declared domains it is the MCP Apps restrictive
 * default (inline script and style, `data:` images and media, no network); declared domains widen only their
 * own directive. Forms post nowhere and workers, objects and plugins never load.
 */
export function viewCsp(fence: McpAppFence): string {
  const resources = fence.resource.map(source).join(' ')
  const extra = resources ? ` ${resources}` : ''

  return [
    "default-src 'none'",
    `script-src 'unsafe-inline'${extra}`,
    `style-src 'unsafe-inline'${extra}`,
    `img-src data: blob:${extra}`,
    `media-src data: blob:${extra}`,
    `font-src data:${extra}`,
    `connect-src ${list(fence.connect, "'none'")}`,
    `frame-src ${list(fence.frame, "'none'")}`,
    `base-uri ${list(fence.baseUri, "'none'")}`,
    "form-action 'none'",
    "object-src 'none'",
    "worker-src 'none'",
    "manifest-src 'none'"
  ].join('; ')
}
