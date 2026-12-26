/**
 * Native Tokenless plugin for DeepSeek Harness (dsh).
 *
 * This entry intentionally has no dsh runtime imports. DSH supplies the
 * Cordis event types at runtime, while the only process boundary is the
 * installed Tokenless CLI. Keeping the entry dependency-free lets ANOLISA
 * install one self-contained bundle without running npm in $DSH_HOME.
 */
import { execFile } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import {
  accessSync,
  appendFileSync,
  constants,
  lstatSync,
  mkdirSync,
  readFileSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import { delimiter, isAbsolute, join, resolve } from 'node:path'

const PLUGIN_NAME = 'anolisa-tokenless'
const DEFAULT_AGENT_ID = 'dsh'
const DEFAULT_TIMEOUT_MS = 3000
const DEFAULT_MAX_BUFFER = 2 * 1024 * 1024
const DSH_TOKENLESS_DATA_DIR = 'DSH_TOKENLESS_DATA_DIR'
const DSH_TOKENLESS_STATS_DB = 'DSH_TOKENLESS_STATS_DB'
const DSH_TOKENLESS_STASH_DB = 'DSH_TOKENLESS_STASH_DB'
const TOKENLESS_RETRIEVE_COMMAND_RE = /^[ \t]*(?:"tokenless"|'tokenless'|tokenless)[ \t]+retrieve[ \t]+(?:"(?:[0-9a-f]{24}|<<tokenless:[0-9a-f]{24}>>)"|'(?:[0-9a-f]{24}|<<tokenless:[0-9a-f]{24}>>)'|[0-9a-f]{24})[ \t]*$/i

// DSH does not expose content origin, so map its built-in tool names at the
// host boundary. Core owns every compression decision after this translation.
// tests/test-dsh-adapter.sh checks both sets against common/hooks/tool_categories.json.
const FILE_TOOLS = new Set([
  'read',
  'read_file',
  'read_many_files',
  'glob',
  'search_file',
  'list_directory',
  'list_dir',
  'grep',
  'grep_code',
  'grep_search',
  'search_files',
  'lsp',
  'notebookread',
  'notebook_read',
  'write',
  'edit',
])

const COMMAND_TOOLS = new Set([
  'bash',
  'pwsh',
  'powershell',
  'shell',
  'exec',
  'terminal',
  'run_shell_command',
  'run_in_terminal',
  'get_terminal_output',
  'execute_command',
  'process',
  'run_command',
])

const INTERRUPTED_CODES = new Set(['ABORTED', 'ABORTED_BEFORE_DISPATCH'])

/** Return a plain config value or the supplied fallback. */
function valueOr(config, key, fallback) {
  return config && Object.prototype.hasOwnProperty.call(config, key)
    ? config[key]
    : fallback
}

/** Return whether PreTool RTK retry suggestions are enabled by config. */
function parseRtkEnabled(config) {
  const raw = valueOr(config, 'rtkEnabled', false)
  if (typeof raw === 'boolean') return raw
  if (typeof raw === 'number') return raw === 1
  if (typeof raw === 'string') {
    return ['1', 'true', 'yes'].includes(raw.trim().toLowerCase())
  }
  return false
}

/** Resolve the executable without installing or mutating a DSH profile. */
function tokenlessBinary(config) {
  const configured = valueOr(config, 'tokenlessBin', undefined)
  if (typeof configured === 'string' && configured.length > 0) return configured
  return process.env.TOKENLESS_BIN || 'tokenless'
}

/** Keep Core and DSH's sandboxed shell on the same writable state directory. */
function tokenlessDataDir(exec, overrideDir) {
  if (typeof overrideDir === 'string' && overrideDir.length > 0) return overrideDir
  const configured = process.env.TOKENLESS_DATA_DIR
  if (typeof configured === 'string' && configured.length > 0) return configured
  const sessionCwd = exec?.agent?.session?.header?.cwd
  const workspace = typeof sessionCwd === 'string' && isAbsolute(sessionCwd)
    ? sessionCwd
    : process.cwd()
  return join(workspace, '.tokenless')
}

/** Prevent default workspace state from becoming a source-control candidate. */
function prepareTokenlessDataDir(exec, overrideDir) {
  if (typeof overrideDir === 'string' && overrideDir.length > 0) return overrideDir
  if (typeof process.env.TOKENLESS_DATA_DIR === 'string'
    && process.env.TOKENLESS_DATA_DIR.length > 0) return process.env.TOKENLESS_DATA_DIR
  const dataDir = tokenlessDataDir(exec)

  mkdirSync(dataDir, { recursive: true, mode: 0o700 })
  if (!lstatSync(dataDir).isDirectory()) {
    throw new Error(`Tokenless state path is not a directory: ${dataDir}`)
  }
  const ignorePath = join(dataDir, '.gitignore')
  try {
    writeFileSync(ignorePath, '*\n', { encoding: 'utf8', flag: 'wx', mode: 0o600 })
  } catch (error) {
    if (error?.code !== 'EEXIST') throw error
    const metadata = lstatSync(ignorePath)
    if (!metadata.isFile() || metadata.isSymbolicLink()) {
      throw new Error(`Tokenless state ignore file is unsafe: ${ignorePath}`)
    }
    const contents = readFileSync(ignorePath, 'utf8')
    if (!contents.split(/\r?\n/).includes('*')) {
      appendFileSync(
        ignorePath,
        `${contents.endsWith('\n') || contents.length === 0 ? '' : '\n'}*\n`,
      )
    }
  }
  return dataDir
}

/** Publish the state overrides that DSH strips from model shell commands. */
function tokenlessShellEnvironment(exec, overrideDir) {
  const environment = {
    [DSH_TOKENLESS_DATA_DIR]: tokenlessDataDir(exec, overrideDir),
  }
  for (const [source, target] of [
    ['TOKENLESS_STATS_DB', DSH_TOKENLESS_STATS_DB],
    ['TOKENLESS_STASH_DB', DSH_TOKENLESS_STASH_DB],
  ]) {
    const value = process.env[source]
    if (typeof value === 'string' && value.length > 0) environment[target] = value
  }
  return environment
}

/** Resolve one bare executable using the path inherited by DSH shell commands. */
function executableOnPath(name) {
  if (typeof process.env.PATH !== 'string') return undefined
  for (const directory of process.env.PATH.split(delimiter)) {
    // A future Marker call may use a different shell workdir, so a
    // cwd-relative entry cannot establish a stable executable identity.
    if (!isAbsolute(directory)) return undefined
    const candidate = join(directory, name)
    try {
      accessSync(candidate, constants.X_OK)
      if (statSync(candidate).isFile()) return candidate
    } catch {
      continue
    }
  }
  return undefined
}

/** Require compression and Marker recovery to invoke the same CLI file. */
function tokenlessRetrieveCommandAvailable(config) {
  const markerBinary = executableOnPath('tokenless')
  if (markerBinary === undefined) return false
  const selected = tokenlessBinary(config)
  const selectedBinary = isAbsolute(selected)
    ? selected
    : (selected.includes('/') ? resolve(selected) : executableOnPath(selected))
  if (selectedBinary === undefined) return false
  try {
    accessSync(selectedBinary, constants.X_OK)
    const markerStat = statSync(markerBinary)
    const selectedStat = statSync(selectedBinary)
    return selectedStat.isFile()
      && markerStat.dev === selectedStat.dev
      && markerStat.ino === selectedStat.ino
  } catch {
    return false
  }
}

/** Convert one process limit to a positive finite integer. */
function positiveInteger(value, fallback) {
  return Number.isInteger(value) && value > 0 ? value : fallback
}

/** Return the only DSH content shape that can be replaced without schema loss. */
function singleText(content) {
  if (!Array.isArray(content) || content.length !== 1) return undefined
  const [block] = content
  if (!block || block.type !== 'text' || typeof block.text !== 'string') return undefined
  return block.text
}

/** Treat shell-shaped values as execution status only for known command tools. */
function commandFailed(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const exitCode = value.exit_code ?? value.exitCode
  const numericExit = typeof exitCode === 'number'
    ? exitCode
    : (typeof exitCode === 'string' && /^-?\d+$/.test(exitCode.trim())
        ? Number(exitCode)
        : 0)
  return numericExit !== 0
    || (typeof value.signal === 'string' && value.signal.length > 0)
    || value.timed_out === true
    || value.timedOut === true
    || value.isError === true
    || value.success === false
    || value.ok === false
}

/** Match the host bash tool's `renderResult` framing for dual-stream output.
 *
 * Stdout comes first, then a marked stderr section behind a single newline,
 * which stdout usually already ends with. Status markers such as
 * `[exit code: N]` follow and are not part of this frame.
 */
function renderShellStreams(stdout, stderr) {
  let body = stdout
  if (stderr.length > 0) {
    if (body.length > 0 && !body.endsWith('\n')) body += '\n'
    body += `[stderr]\n${stderr}`
  }
  return body
}

/** Put a shortened stderr back between its section marker and the host tail.
 *
 * The host starts the status markers behind the stream on a new line, adding
 * one only when the stderr text did not end with it. Keep exactly that break.
 */
function renderDominantStderr(head, stderr, hostTail) {
  const tail = hostTail.startsWith('\n') ? hostTail.slice(1) : hostTail
  const body = head + stderr
  if (tail.length === 0 || body.endsWith('\n')) return body + tail
  return `${body}\n${tail}`
}

/** Return the dominant stream of a foreground shell result and its host framing.
 *
 * A result beside a non-empty stderr is split only when the host text starts
 * with the frame rebuilt from both streams. The longer stream, stdout on a tie,
 * is the one offered to Core; the other stays verbatim in its own section. The
 * host places a truncation notice behind the text of a truncated stream, so
 * that stream is never offered: a truncated stdout keeps the rendered path, and
 * so does a truncated stderr when stderr is the longer stream. When stdout is
 * offered, a truncated stderr and its notice ride in the host tail. Anything
 * else the host rendered, such as another framing or a
 * placeholder, keeps the rendered-text path so no host output is dropped.
 */
function structuredShellStreams(value, rendered) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined
  if (value.kind !== 'foreground') return undefined
  const stdout = value.stdout
  const stderr = value.stderr
  if (!stdout || typeof stdout !== 'object' || Array.isArray(stdout)
    // A truncated stdout keeps its notice; never offer it without that notice.
    || typeof stdout.text !== 'string' || stdout.truncated === true) return undefined
  if (!stderr || typeof stderr !== 'object' || Array.isArray(stderr)
    || typeof stderr.text !== 'string' || stderr.text.length === 0) return undefined
  const stderrLeads = stderr.text.length > stdout.text.length
  if (stderrLeads && stderr.truncated === true) return undefined
  const frame = renderShellStreams(stdout.text, stderr.text)
  if (!rendered.startsWith(frame)) return undefined
  return {
    stderrLeads,
    // The stream offered to Core.
    primary: stderrLeads ? stderr.text : stdout.text,
    stderr: stderr.text,
    // Host text ahead of a dominant stderr: stdout, the separating newline
    // and the section marker.
    head: stderrLeads ? frame.slice(0, frame.length - stderr.text.length) : '',
    hostTail: rendered.slice(frame.length),
  }
}

/** Extract the failure payload while leaving diagnostic classification to Core. */
function failureText(result, value) {
  const parts = []
  if (result?.isError === true && typeof result.error?.message === 'string') {
    parts.push(result.error.message)
  }
  if (Array.isArray(result?.content)) {
    parts.push(...result.content
      .filter((block) => block?.type === 'text' && typeof block.text === 'string')
      .map((block) => block.text))
  }
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const stderr = value.stderr
    if (typeof stderr === 'string') {
      parts.push(stderr)
    } else if (stderr && typeof stderr.text === 'string') {
      parts.push(stderr.text)
    }
    if (typeof value.error === 'string') {
      parts.push(value.error)
    } else if (value.error && typeof value.error.message === 'string') {
      parts.push(value.error.message)
    } else if (value.error && typeof value.error === 'object') {
      let serialized
      try {
        serialized = JSON.stringify(value.error)
      } catch {
        serialized = String(value.error)
      }
      if (typeof serialized === 'string') parts.push(serialized)
    }
    if (typeof value.signal === 'string' && value.signal.length > 0) {
      parts.push(`terminated by signal: ${value.signal}`)
    }
    if (!parts.some((part) => part.length > 0)) {
      const stdout = value.stdout
      if (typeof stdout === 'string') {
        parts.push(stdout)
      } else if (stdout && typeof stdout.text === 'string') {
        parts.push(stdout.text)
      }
    }
  }
  return parts.filter((part) => part.length > 0).join('\n')
}

/** Construct a valid plugin-owned user message without importing DSH modules. */
function diagnosticContext(text) {
  return {
    id: randomUUID(),
    role: 'user',
    content: [{ type: 'text', text }],
    source: {
      kind: 'plugin',
      plugin: PLUGIN_NAME,
      form: 'notice',
      summary: text.slice(0, 120),
    },
  }
}

/** Add Core's diagnostic to a decision while preserving waterfall output. */
function withDiagnostic(decision, diagnostic) {
  if (typeof diagnostic !== 'string' || diagnostic.length === 0) return decision
  return {
    ...decision,
    additionalContexts: [
      ...(Array.isArray(decision.additionalContexts) ? decision.additionalContexts : []),
      diagnosticContext(diagnostic),
    ],
  }
}

/** Map a DSH tool name to the explicit PostTool content origin. */
function contentOrigin(toolName) {
  const normalized = toolName.toLowerCase()
  if (FILE_TOOLS.has(normalized)) return 'file_content'
  if (COMMAND_TOOLS.has(normalized)) return 'command_output'
  return 'api_response'
}

/** Recognize the exact local recovery command emitted by Tokenless markers. */
function isTokenlessRetrieveCommand(toolName, args) {
  if (!COMMAND_TOOLS.has(toolName.toLowerCase())) return false
  if (!args || typeof args !== 'object' || Array.isArray(args)) return false
  if (typeof args.command !== 'string') return false
  return TOKENLESS_RETRIEVE_COMMAND_RE.test(args.command)
}

/** Execute a child process with bounded output and explicit stdin. */
function runTokenless(binary, request, options) {
  return new Promise((resolve, reject) => {
    let child
    try {
      child = execFile(binary, ['compress'], options, (error, stdout) => {
        if (error) {
          reject(error)
          return
        }
        resolve(stdout)
      })
    } catch (error) {
      reject(error)
      return
    }
    child.stdin?.on('error', () => {})
    child.stdin?.end(JSON.stringify(request))
  })
}

/** Deliver operation telemetry without letting hook exceptions break fail-open. */
function safeOnOperation(hooks, payload) {
  if (typeof hooks?.onOperation !== 'function') return
  try {
    hooks.onOperation(payload)
  } catch {
    // Telemetry errors must never propagate into DSH or trigger a duplicate report.
  }
}

/** Run one lifecycle operation and reject malformed transport responses. */
async function runOperation(request, exec, config, hooks = {}) {
  const startedAt = Date.now()
  let dataDir
  try {
    const binary = typeof hooks.resolveBinary === 'function'
      ? hooks.resolveBinary(config)
      : tokenlessBinary(config)
    if (typeof binary !== 'string' || binary.length === 0) {
      safeOnOperation(hooks, {
        operation: request.operation,
        request,
        skipped: 'binary_unavailable',
        exec,
      })
      return undefined
    }
    dataDir = prepareTokenlessDataDir(exec, hooks.resolveDataDir?.(exec, config))
    const baseEnv = {
      ...process.env,
      TOKENLESS_DATA_DIR: dataDir,
    }
    const env = typeof hooks.resolveEnv === 'function'
      ? hooks.resolveEnv(exec, config, baseEnv)
      : baseEnv
    const stdout = await runTokenless(binary, request, {
      timeout: positiveInteger(valueOr(config, 'timeoutMs', undefined), DEFAULT_TIMEOUT_MS),
      maxBuffer: positiveInteger(valueOr(config, 'maxBuffer', undefined), DEFAULT_MAX_BUFFER),
      encoding: 'utf8',
      windowsHide: true,
      signal: exec.signal,
      cwd: request.operation === 'pre_tool' ? exec.agent?.session?.header?.cwd : undefined,
      env,
    })
    const response = JSON.parse(stdout)
    if (!response || typeof response !== 'object' || Array.isArray(response)
      || response.protocol_version !== 2 || response.operation !== request.operation
      || !response.result || typeof response.result !== 'object' || Array.isArray(response.result)) {
      safeOnOperation(hooks, {
        operation: request.operation,
        request,
        error: new Error('Malformed Tokenless protocol v2 response'),
        dataDir,
        exec,
        durationMs: Date.now() - startedAt,
      })
      return undefined
    }
    safeOnOperation(hooks, {
      operation: request.operation,
      request,
      response: response.result,
      dataDir,
      exec,
      durationMs: Date.now() - startedAt,
    })
    return response.result
  } catch (error) {
    safeOnOperation(hooks, {
      operation: request.operation,
      request,
      error,
      dataDir,
      exec,
      durationMs: Date.now() - startedAt,
    })
    return undefined
  }
}

/** Resolve the protocol v2 recovery capability for the current host setup. */
function resolveRecovery(config, hooks) {
  if (typeof hooks?.resolveRecovery === 'function') {
    const method = hooks.resolveRecovery(config)
    if (method && typeof method === 'object' && typeof method.kind === 'string') return method
  }
  return { kind: tokenlessRetrieveCommandAvailable(config) ? 'shell' : 'none' }
}

/** Build one operation request from the DSH execution boundary. */
function postToolRequest(
  exec,
  config,
  content,
  status,
  origin,
  replaceOutput,
  resultKind,
  recovery,
  extra = {},
) {
  const attribution = {
    agent_id: String(valueOr(config, 'agentId', DEFAULT_AGENT_ID)),
  }
  if (typeof exec.agent?.id === 'string' && exec.agent.id.length > 0) {
    attribution.session_id = exec.agent.id
  }
  if (typeof exec.callId === 'string' && exec.callId.length > 0) {
    attribution.tool_use_id = exec.callId
  }
  const input = {
    result_kind: resultKind,
    tool_name: exec.name,
    content,
    status,
    content_origin: origin,
    output_optimization: 'none',
    capabilities: {
      replace_output: replaceOutput,
      recovery: recovery ?? { kind: 'none' },
      replace_with_text: replaceOutput,
    },
  }
  // Core reports a plain file print (`cat page.html`) as file_read from the
  // command line, so the page stays verbatim while data still compresses.
  if (origin === 'command_output' && typeof exec.arguments?.command === 'string') {
    input.command = exec.arguments.command
  }
  if (Number.isInteger(extra?.exitCode)) {
    input.exit_code = extra.exitCode
  }
  return {
    protocol_version: 2,
    operation: 'post_tool',
    attribution,
    input,
  }
}

/** Register DSH's tool lifecycle seams with Tokenless Core. */
export function apply(ctx, config = {}, hooks = {}) {
  const compressionEnabled = valueOr(config, 'responseCompressionEnabled', true) !== false
  const rtkEnabled = parseRtkEnabled(config)
  // Suggestions are scoped to the host's Agent object. The next call has a
  // new callId, but its exact suggested command still belongs to RTK.
  const suggestedCommands = new WeakMap()

  ctx.shellEnv.register({
    name: PLUGIN_NAME,
    variables: {
      [DSH_TOKENLESS_DATA_DIR]: {
        description: 'Workspace-local Tokenless state used by Marker recovery.',
      },
      [DSH_TOKENLESS_STATS_DB]: {
        description: 'Tokenless statistics database selected by the DSH host.',
      },
      [DSH_TOKENLESS_STASH_DB]: {
        description: 'Tokenless Stash database selected by the DSH host.',
      },
      ...(hooks.shellEnvVariables ?? {}),
    },
    resolve: (exec) => {
      const base = tokenlessShellEnvironment(exec, hooks.resolveDataDir?.(exec, config))
      if (typeof hooks.shellEnvExtra !== 'function') return base
      return { ...base, ...hooks.shellEnvExtra(exec, config) }
    },
  })

  if (rtkEnabled) ctx.on('tools/pre-execute', async (exec, next) => {
    const decision = await next()
    if (decision.kind !== 'allow' || exec.signal?.aborted || exec.parent !== undefined
      || !exec.agent || !COMMAND_TOOLS.has(exec.name.toLowerCase())
      || typeof exec.arguments?.command !== 'string') return decision
    const command = exec.arguments.command
    if (suggestedCommands.get(exec.agent)?.has(command)) return decision
    const capabilities = { replace_arguments: false, block_and_suggest: true }
    if (!compressionEnabled) {
      capabilities.post_tool_replacement = 'none'
    } else if (resolveRecovery(config, hooks).kind === 'none') {
      capabilities.post_tool_replacement = 'lossless_only'
    }
    const response = await runOperation({
      protocol_version: 2,
      operation: 'pre_tool',
      attribution: {
        agent_id: String(valueOr(config, 'agentId', DEFAULT_AGENT_ID)),
        session_id: exec.agent.id,
        tool_use_id: exec.callId,
      },
      input: {
        tool_name: exec.name.toLowerCase() === 'pwsh' ? 'PowerShell' : exec.name,
        arguments: exec.arguments,
        command_field: 'command',
        capabilities,
      },
    }, exec, config, hooks)
    const rewritten = response?.arguments?.command
    if (response?.action !== 'block_and_suggest' || response.output_optimization !== 'rtk'
      || typeof rewritten !== 'string' || rewritten === command) return decision
    let commands = suggestedCommands.get(exec.agent)
    if (!commands) suggestedCommands.set(exec.agent, commands = new Set())
    commands.delete(rewritten)
    if (commands.size >= 1024) commands.delete(commands.values().next().value)
    commands.add(rewritten)
    // DSH records and freezes arguments before this hook. Preserve that audit
    // boundary and let the model submit the suggested command as a new call.
    return { kind: 'deny', reason: `[tokenless:rewrite] Re-execute as: ${rewritten}` }
  })

  ctx.on('tools/post-execute', async (exec, result, next) => {
    // Consume even when a later policy rejects the result or the call aborts.
    const rtkOutput = exec.agent && COMMAND_TOOLS.has(exec.name.toLowerCase())
      && exec.parent === undefined
      && suggestedCommands.get(exec.agent)?.delete(exec.arguments?.command)
    // DSH post-execute is a waterfall; later policies own the final projection.
    const decision = await next()
    if (decision.kind !== 'accept' || exec.signal?.aborted) return decision

    const toolName = exec.name.toLowerCase()
    const isCommand = COMMAND_TOOLS.has(toolName)
    const replacesValue = Object.prototype.hasOwnProperty.call(decision, 'value')
    const effectiveValue = replacesValue ? decision.value : result.value
    const structuredFailure = isCommand && commandFailed(effectiveValue)

    if (replacesValue) {
      if (!structuredFailure) return decision
      const content = failureText(undefined, effectiveValue)
      const request = postToolRequest(
        exec,
        config,
        content,
        'error',
        'command_output',
        false,
        'tool',
        { kind: 'none' },
      )
      const response = await runOperation(request, exec, config, hooks)
      const diagnostic = response?.disposition === 'tool_error'
        ? response.additional_context
        : undefined
      return withDiagnostic(decision, diagnostic)
    }

    const abortCode = result?.isError === true ? result.error?.info?.code : undefined
    const interrupted = INTERRUPTED_CODES.has(abortCode)
    const failed = result?.isError === true || structuredFailure
    const status = interrupted ? 'interrupted' : (failed ? 'error' : 'success')

    if (status === 'success') {
      if (!compressionEnabled || exec.parent !== undefined) return decision
      const effectiveContent = decision.content ?? result.content
      const rendered = singleText(effectiveContent)
      const streams = decision.content === undefined && isCommand
        && rendered !== undefined
        ? structuredShellStreams(effectiveValue, rendered)
        : undefined
      const content = streams ? streams.primary : rendered
      if (content === undefined) return decision
      const retrieveResult = isTokenlessRetrieveCommand(exec.name, exec.arguments)
        || Boolean(hooks.isRetrieveCall?.(exec))
      const request = postToolRequest(
        exec,
        config,
        content,
        status,
        contentOrigin(exec.name),
        true,
        retrieveResult ? 'retrieve' : 'tool',
        retrieveResult ? { kind: 'none' } : resolveRecovery(config, hooks),
      )
      if (rtkOutput) {
        request.input.output_optimization = 'rtk'
        request.input.capabilities.recovery = { kind: 'none' }
      }
      const response = await runOperation(request, exec, config, hooks)
      if (response?.disposition !== 'applied' || typeof response.output !== 'string') {
        return decision
      }
      if (streams) {
        // Keep the other stream and whatever the host rendered around the
        // frame, such as its trailing exit-code line, and only shrink the
        // model-visible UTF-8 payload relative to the rendered text.
        const updated = (streams.stderrLeads
          ? renderDominantStderr(streams.head, response.output, streams.hostTail)
          : renderShellStreams(response.output, streams.stderr) + streams.hostTail)
        if (Buffer.byteLength(updated, 'utf8') >= Buffer.byteLength(rendered, 'utf8')) return decision
        return {
          ...decision,
          content: [{ type: 'text', text: updated }],
        }
      }
      return {
        ...decision,
        content: [{ type: 'text', text: response.output }],
      }
    }

    const effectiveContent = decision.content ?? result.content
    const singleErrorText = singleText(effectiveContent)
    const rawExit = effectiveValue && typeof effectiveValue === 'object' && !Array.isArray(effectiveValue)
      ? (effectiveValue.exit_code ?? effectiveValue.exitCode)
      : undefined
    const parsedExit = Number.isInteger(rawExit)
      ? rawExit
      : (typeof rawExit === 'string' && /^-?\d+$/.test(rawExit.trim()) ? Number(rawExit) : undefined)
    const retrieveCommand = isTokenlessRetrieveCommand(exec.name, exec.arguments)
      || Boolean(hooks.isRetrieveCall?.(exec))
    const signaledOrTimedOut = (typeof effectiveValue?.signal === 'string' && effectiveValue.signal.length > 0)
      || effectiveValue?.timedOut === true
      || effectiveValue?.timed_out === true
    if (
      status === 'error'
      && isCommand
      && structuredFailure
      && result?.isError !== true
      && compressionEnabled
      && exec.parent === undefined
      && !retrieveCommand
      && !signaledOrTimedOut
      && parsedExit !== undefined
      && singleErrorText !== undefined
      && singleErrorText.length > 0
    ) {
      const request = postToolRequest(
        exec,
        config,
        singleErrorText,
        'error',
        contentOrigin(exec.name),
        true,
        'tool',
        rtkOutput ? { kind: 'none' } : resolveRecovery(config, hooks),
        { exitCode: parsedExit },
      )
      if (rtkOutput) {
        request.input.output_optimization = 'rtk'
        request.input.capabilities.recovery = { kind: 'none' }
      }
      const response = await runOperation(request, exec, config, hooks)
      if (response?.disposition === 'applied' && typeof response.output === 'string') {
        return {
          ...decision,
          content: [{ type: 'text', text: response.output }],
        }
      }
      const diagnostic = response?.disposition === 'tool_error'
        ? response.additional_context
        : undefined
      return withDiagnostic(decision, diagnostic)
    }

    const effectiveResult = decision.content === undefined
      ? result
      : { ...result, content: decision.content }
    const content = structuredFailure
      ? failureText(undefined, effectiveValue)
      : failureText(effectiveResult)
    const request = postToolRequest(
      exec,
      config,
      content,
      status,
      contentOrigin(exec.name),
      false,
      'tool',
      { kind: 'none' },
    )
    const response = await runOperation(request, exec, config, hooks)
    const diagnostic = response?.disposition === 'tool_error'
      ? response.additional_context
      : undefined
    return withDiagnostic(decision, diagnostic)
  })
}

export const name = PLUGIN_NAME
export const inject = ['tools', 'shellEnv']
export {
  COMMAND_TOOLS,
  DEFAULT_AGENT_ID,
  DEFAULT_MAX_BUFFER,
  DEFAULT_TIMEOUT_MS,
  parseRtkEnabled,
  positiveInteger,
  prepareTokenlessDataDir,
  runTokenless,
  tokenlessDataDir,
  tokenlessRetrieveCommandAvailable,
  valueOr,
}
