/**
 * Original-output recovery integration for DSH.
 *
 * DSH's shellEnv service only exposes DSH_* variables and cannot mutate PATH,
 * so the plugin registers the static `tokenless_retrieve` host tool matching
 * Tokenless Protocol v2 `RecoveryMethod::Tool`. Retrieval runs inside the host
 * process against the bundled CLI binary and the session's active data
 * directory, preserving recovery without a global `tokenless` install and
 * inside read-only local sandboxes.
 */
import {
  COMMAND_TOOLS,
  DEFAULT_AGENT_ID,
  DEFAULT_MAX_BUFFER,
  DEFAULT_TIMEOUT_MS,
  positiveInteger,
  runTokenless,
  tokenlessDataDir,
  tokenlessRetrieveCommandAvailable,
  valueOr,
} from './upstream-adapter.js'

export const RETRIEVE_TOOL_NAME = 'tokenless_retrieve'
const MIN_RETRIEVE_MAX_BUFFER = 16 * 1024 * 1024
const MAX_TRACKED_SESSIONS = 256
const MAX_MARKERS_PER_SESSION = 4096
const HASH_RE = /^[0-9a-f]{24}$/i
const VISIBLE_EVENT_TYPES = new Set([
  'tool/result',
  'user/message',
  'assistant/message',
  'system/message',
  'developer/message',
])
const SHELL_RETRIEVE_SUFFIX_RE = /[ \t]+retrieve[ \t]+(?:"(?:[0-9a-f]{24}|<<tokenless:[0-9a-f]{24}>>)"|'(?:[0-9a-f]{24}|<<tokenless:[0-9a-f]{24}>>)'|[0-9a-f]{24})[ \t]*$/i

function escapeRegExp(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

/** Return whether text may contain a Tokenless recovery reference. */
function mayContainRecoveryReference(text) {
  return typeof text === 'string' && (
    text.includes('<<tokenless:')
    || text.includes('tokenless retrieve ')
    || text.includes('hash_or_marker=')
  )
}

/** Collect visible text fragments from a DSH session event or message object. */
function collectVisibleTexts(node, out) {
  if (!node) return
  if (typeof node === 'string') {
    if (mayContainRecoveryReference(node)) out.push(node)
    return
  }
  if (Array.isArray(node)) {
    for (const item of node) collectVisibleTexts(item, out)
    return
  }
  if (typeof node !== 'object' || node.type === 'reasoning') return
  if (typeof node.text === 'string' && mayContainRecoveryReference(node.text)) {
    out.push(node.text)
  }
  if (Array.isArray(node.content)) {
    collectVisibleTexts(node.content, out)
  } else if (typeof node.content === 'string' && mayContainRecoveryReference(node.content)) {
    out.push(node.content)
  }
  if (node.message && typeof node.message === 'object') {
    collectVisibleTexts(node.message, out)
  }
  if (node.data && typeof node.data === 'object') {
    collectVisibleTexts(node.data, out)
  }
}

/** Create recovery controller managing marker visibility and `tokenless_retrieve`. */
export function createRecoveryController({
  ctx,
  config = {},
  binaryManager,
  resolveDataDir,
  resolveEnv,
  onObserved,
  onError,
}) {
  const agentId = String(valueOr(config, 'agentId', DEFAULT_AGENT_ID))
  const mode = String(valueOr(config, 'recoveryMode', 'auto')).trim().toLowerCase()
  const timeoutMs = positiveInteger(valueOr(config, 'timeoutMs', undefined), DEFAULT_TIMEOUT_MS)
  const retrieveMaxBuffer = Math.max(
    positiveInteger(valueOr(config, 'maxBuffer', undefined), DEFAULT_MAX_BUFFER),
    MIN_RETRIEVE_MAX_BUFFER,
  )

  /** @type {Map<string, { lastSeq: number, markers: Set<string> }>} */
  const sessions = new Map()
  let toolRegistered = false
  let toolRegisterError

  function getOrCreateSession(sessionId) {
    let entry = sessions.get(sessionId)
    if (entry) {
      // Refresh LRU ordering.
      sessions.delete(sessionId)
      sessions.set(sessionId, entry)
      return entry
    }
    if (sessions.size >= MAX_TRACKED_SESSIONS) {
      const oldestKey = sessions.keys().next().value
      if (oldestKey !== undefined) sessions.delete(oldestKey)
    }
    entry = { lastSeq: 0, markers: new Set() }
    sessions.set(sessionId, entry)
    return entry
  }

  function addMarkers(sessionId, markers) {
    if (typeof sessionId !== 'string' || sessionId.length === 0 || !Array.isArray(markers)) return
    const entry = getOrCreateSession(sessionId)
    for (const raw of markers) {
      if (typeof raw !== 'string') continue
      const normalized = raw.trim().toLowerCase()
      if (!HASH_RE.test(normalized)) continue
      if (entry.markers.size >= MAX_MARKERS_PER_SESSION) {
        const oldest = entry.markers.values().next().value
        if (oldest !== undefined) entry.markers.delete(oldest)
      }
      entry.markers.add(normalized)
    }
  }

  function sessionIdFor(agent, exec) {
    const id = agent?.id ?? agent?.session?.id ?? exec?.agent?.id ?? exec?.agent?.session?.id ?? exec?.sessionId
    return typeof id === 'string' && id.length > 0 ? id : undefined
  }

  function buildEnv(exec) {
    const dataDir = resolveDataDir(exec, config) ?? tokenlessDataDir(exec)
    const baseEnv = { ...process.env, TOKENLESS_DATA_DIR: dataDir }
    return { dataDir, env: resolveEnv(exec, config, baseEnv) }
  }

  async function scanCandidateTexts(sessionId, texts, exec, signal) {
    if (texts.length === 0) return true
    if (signal?.aborted) return false
    const binary = binaryManager.getBinaryPath()
    if (!binary) return false
    const { dataDir, env } = buildEnv(exec)
    const request = {
      protocol_version: 2,
      operation: 'before_model',
      attribution: { agent_id: agentId, session_id: sessionId },
      input: {
        tools: [],
        visible_context: { texts },
        capabilities: {
          replace_tools: false,
          recovery: toolRegistered ? { kind: 'tool', name: RETRIEVE_TOOL_NAME } : { kind: 'shell' },
        },
      },
    }
    try {
      const stdout = await runTokenless(binary, request, {
        timeout: timeoutMs,
        maxBuffer: DEFAULT_MAX_BUFFER,
        encoding: 'utf8',
        windowsHide: true,
        signal,
        env,
      })
      const parsed = JSON.parse(stdout)
      if (parsed?.protocol_version !== 2 || parsed?.operation !== 'before_model'
        || !Array.isArray(parsed?.result?.visible_markers)) {
        return false
      }
      addMarkers(sessionId, parsed.result.visible_markers)
      onObserved?.({ dataDir, sessionId, cwd: exec?.agent?.session?.header?.cwd })
      return !signal?.aborted
    } catch (error) {
      onError?.('before_model', error)
      return false
    }
  }

  /** Incrementally scan unread DSH session events for model-visible markers. */
  async function syncSessionMarkers(agent, extraMessages, signal) {
    if (signal?.aborted) return
    const sessionId = sessionIdFor(agent)
    if (!sessionId) return
    const entry = getOrCreateSession(sessionId)
    const startSeq = entry.lastSeq
    let nextSeq = startSeq
    let readOk = true
    const eventTexts = []
    const session = agent?.session
    if (typeof session?.readEvents === 'function') {
      try {
        const events = await session.readEvents(startSeq)
        if (signal?.aborted) return
        if (Array.isArray(events) && events.length > 0) {
          nextSeq = startSeq + events.length
          for (const event of events) {
            if (event && VISIBLE_EVENT_TYPES.has(event.type)) {
              collectVisibleTexts(event.data ?? event, eventTexts)
            }
          }
        }
      } catch (error) {
        readOk = false
        onError?.('read_events', error)
      }
    }
    const candidateTexts = [...eventTexts]
    if (Array.isArray(extraMessages) && extraMessages.length > 0) {
      collectVisibleTexts(extraMessages, candidateTexts)
    }
    let scanOk = true
    if (candidateTexts.length > 0) {
      scanOk = await scanCandidateTexts(sessionId, candidateTexts, { agent }, signal)
    }
    // Advance lastSeq monotonically only after unread event candidates succeed so
    // an aborted turn or not-yet-ready CLI never skips still-visible markers.
    if (readOk && !signal?.aborted && (eventTexts.length === 0 || scanOk) && nextSeq > entry.lastSeq) {
      entry.lastSeq = nextSeq
    }
  }

  async function executeRetrieve(args, exec) {
    const hashOrMarker = typeof args?.hash_or_marker === 'string' ? args.hash_or_marker.trim() : ''
    if (!hashOrMarker) {
      throw new Error('tokenless_retrieve requires a non-empty hash_or_marker string.')
    }
    const binary = binaryManager.getBinaryPath()
    if (!binary) {
      const status = binaryManager.getStatus()
      throw new Error(
        status.error
          ? `Bundled Tokenless CLI is unavailable: ${status.error}`
          : `Bundled Tokenless CLI is not ready (status: ${status.status}).`,
      )
    }
    const sessionId = sessionIdFor(exec?.agent, exec)
    if (sessionId) {
      const entry = sessions.get(sessionId)
      const normalizedHash = HASH_RE.test(hashOrMarker)
        ? hashOrMarker.toLowerCase()
        : /^<<tokenless:([0-9a-f]{24})>>$/i.exec(hashOrMarker)?.[1]?.toLowerCase()
      if (!entry || entry.lastSeq === 0 || (normalizedHash && !entry.markers.has(normalizedHash))) {
        await syncSessionMarkers(exec?.agent, undefined, exec?.signal)
      }
    }
    const visibleMarkers = sessionId ? [...(sessions.get(sessionId)?.markers ?? [])] : []
    const { dataDir, env } = buildEnv(exec)
    const attribution = { agent_id: agentId }
    if (sessionId) attribution.session_id = sessionId
    if (typeof exec?.callId === 'string' && exec.callId.length > 0) attribution.tool_use_id = exec.callId

    const request = {
      protocol_version: 2,
      operation: 'retrieve',
      attribution,
      input: {
        hash_or_marker: hashOrMarker,
        visible_markers: visibleMarkers,
      },
    }
    let stdout
    try {
      stdout = await runTokenless(binary, request, {
        timeout: Math.max(timeoutMs, 10_000),
        maxBuffer: retrieveMaxBuffer,
        encoding: 'utf8',
        windowsHide: true,
        signal: exec?.signal,
        env,
      })
    } catch (error) {
      onError?.('retrieve', error)
      throw new Error(`Tokenless retrieve failed: ${error instanceof Error ? error.message : String(error)}`)
    }
    let parsed
    try {
      parsed = JSON.parse(stdout)
    } catch {
      throw new Error('Tokenless retrieve returned malformed JSON.')
    }
    if (parsed?.error) {
      const msg = typeof parsed.error.message === 'string' ? parsed.error.message : JSON.stringify(parsed.error)
      throw new Error(`Tokenless retrieve rejected: ${msg}`)
    }
    const result = parsed?.result
    if (!result || typeof result.hash !== 'string' || typeof result.payload !== 'string') {
      throw new Error('Tokenless retrieve returned an incomplete protocol v2 response.')
    }
    onObserved?.({ dataDir, sessionId, cwd: exec?.agent?.session?.header?.cwd })
    return { hash: result.hash, payload: result.payload }
  }

  function install() {
    if ((mode === 'auto' || mode === 'tool') && typeof ctx?.tools?.register === 'function') {
      try {
        ctx.tools.register({
          name: RETRIEVE_TOOL_NAME,
          description: 'Recover the original uncompressed text for a Tokenless stash hash or marker visible in this conversation.',
          parameters: {
            type: 'object',
            properties: {
              hash_or_marker: {
                type: 'string',
                description: 'The 24-character hex hash or <<tokenless:...>> marker emitted by a compressed tool output.',
              },
            },
            required: ['hash_or_marker'],
            additionalProperties: false,
          },
          output: {
            schema: {
              type: 'object',
              properties: {
                hash: { type: 'string' },
                payload: { type: 'string' },
              },
              required: ['hash', 'payload'],
              additionalProperties: false,
            },
            render(_args, value) {
              return [{ type: 'text', text: typeof value?.payload === 'string' ? value.payload : '' }]
            },
          },
          timeoutMs: Math.max(timeoutMs, 10_000),
          execute: executeRetrieve,
        })
        toolRegistered = true
      } catch (error) {
        toolRegisterError = error instanceof Error ? error.message : String(error)
        onError?.('register_retrieve_tool', error)
      }
    }

    if (typeof ctx?.on === 'function') {
      ctx.on('agent/pre-step', async function onPreStep(payload, next) {
        const decision = await next()
        if (decision?.kind === 'reject' || payload?.signal?.aborted) return decision
        const agent = payload?.agent ?? this
        if (agent && binaryManager.getBinaryPath()) {
          await syncSessionMarkers(agent, decision?.messages ?? payload?.messages, payload?.signal)
        }
        return decision
      })
    }
  }

  function resolveRecovery(effectiveConfig) {
    if (mode === 'none') return { kind: 'none' }
    if (!binaryManager.getBinaryPath()) return { kind: 'none' }
    if (mode === 'shell') {
      return tokenlessRetrieveCommandAvailable({
        ...effectiveConfig,
        tokenlessBin: binaryManager.getBinaryPath(),
      })
        ? { kind: 'shell' }
        : { kind: 'none' }
    }
    if (toolRegistered) return { kind: 'tool', name: RETRIEVE_TOOL_NAME }
    if (mode === 'auto' && tokenlessRetrieveCommandAvailable({
      ...effectiveConfig,
      tokenlessBin: binaryManager.getBinaryPath(),
    })) {
      return { kind: 'shell' }
    }
    return { kind: 'none' }
  }

  function isRetrieveCall(exec) {
    if (!exec || typeof exec.name !== 'string') return false
    if (exec.name === RETRIEVE_TOOL_NAME) return true
    if (!COMMAND_TOOLS.has(exec.name.toLowerCase())) return false
    const command = exec.arguments?.command
    if (typeof command !== 'string') return false
    const trimmed = command.trim()
    if (!SHELL_RETRIEVE_SUFFIX_RE.test(trimmed)) return false
    const binary = binaryManager.getBinaryPath()
    if (binary) {
      const escaped = escapeRegExp(binary)
      const re = new RegExp(`^(?:"${escaped}"|'${escaped}'|${escaped})[ \\t]+retrieve[ \\t]+`, 'i')
      if (re.test(trimmed)) return true
    }
    return /^(?:"\$DSH_TOKENLESS_BIN"|"\$\{DSH_TOKENLESS_BIN\}"|\$DSH_TOKENLESS_BIN|\$\{DSH_TOKENLESS_BIN\})[ \t]+retrieve[ \t]+/i.test(trimmed)
  }

  function getStatus() {
    const method = resolveRecovery(config)
    return {
      mode,
      toolRegistered,
      toolName: RETRIEVE_TOOL_NAME,
      toolRegisterError,
      activeMethod: method,
      available: method.kind !== 'none',
      trackedSessions: sessions.size,
    }
  }

  function dispose() {
    sessions.clear()
  }

  return {
    install,
    addMarkers,
    syncSessionMarkers,
    resolveRecovery,
    isRetrieveCall,
    getStatus,
    dispose,
  }
}
