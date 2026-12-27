/**
 * On-demand SQLite statistics, diagnostics, and agent-scoped storage cleanup
 * service for the DSH Tokenless dashboard.
 *
 * Uses Node 22+'s built-in `node:sqlite` (lazy-loaded on first UI query so
 * startup and tool calls stay lightweight). Reuses Tokenless's own `stats.db`
 * and `stash.db`, discovers known workspace/session databases without scanning
 * the whole disk, deduplicates by canonical filesystem identity, and links
 * multi-stage chains using the same adjacency rule as `tokenless-stats`.
 */
import { createHash } from 'node:crypto'
import { accessSync, constants, existsSync } from 'node:fs'
import { homedir } from 'node:os'
import { basename, dirname, isAbsolute, join, resolve } from 'node:path'
import {
  fileIdentity,
  nonEmptyString,
  readGitBranch,
  readTokenlessCoreConfig,
  resolveExplicitOverrides,
  sqliteFileBytes,
} from './paths.js'
import { DEFAULT_AGENT_ID, valueOr } from './upstream-adapter.js'

export const UNSCOPED_SESSION_ID = '__unscoped__'
export const CLEANUP_ACTIONS = Object.freeze([
  'trim-text-30d',
  'trim-text-all',
  'delete-30d',
  'delete-90d',
  'clear-all',
])
const DAY_MS = 24 * 60 * 60 * 1000
const HOUR_MS = 60 * 60 * 1000
const CONTEXT_WINDOW_TOKENS = 128_000
const BRANCH_CACHE_TTL_MS = 10_000
const MAX_ROWS_PER_DB = 200_000
const MAX_SESSION_DETAIL_ROWS = 20_000
const MAX_PAGE_LIMIT = 100
const DEFAULT_PAGE_LIMIT = 20

let sqliteModulePromise

async function loadSqlite() {
  if (!sqliteModulePromise) {
    sqliteModulePromise = import('node:sqlite')
  }
  return sqliteModulePromise
}

function makeDbId(realPath) {
  return createHash('sha256').update(realPath).digest('hex').slice(0, 16)
}

function parseTimestampMs(timestamp, timestampMs) {
  if (typeof timestampMs === 'number' && Number.isFinite(timestampMs) && timestampMs > 0) {
    return timestampMs
  }
  if (typeof timestampMs === 'bigint' && timestampMs > 0n) {
    return Number(timestampMs)
  }
  if (typeof timestamp === 'string' && timestamp.length > 0) {
    const parsed = Date.parse(timestamp)
    if (Number.isFinite(parsed)) return parsed
  }
  return 0
}

function parseAppliedOperations(raw) {
  if (typeof raw !== 'string' || raw.length === 0) return []
  try {
    const parsed = JSON.parse(raw)
    if (Array.isArray(parsed)) return parsed.filter((item) => typeof item === 'string')
  } catch {
    // Ignore malformed legacy metadata.
  }
  return []
}

function formatLineCountExpr(colExpr) {
  return `CASE WHEN ${colExpr} IS NULL OR ${colExpr} = '' THEN 0 ELSE (LENGTH(${colExpr}) - LENGTH(REPLACE(${colExpr}, CHAR(10), '')) + CASE WHEN substr(${colExpr}, -1) = CHAR(10) THEN 0 ELSE 1 END) END`
}

function countLinesJs(text) {
  if (typeof text !== 'string' || text.length === 0) return 0
  let count = 0
  for (let i = 0; i < text.length; i += 1) {
    if (text.charCodeAt(i) === 10) count += 1
  }
  return text.charCodeAt(text.length - 1) === 10 ? count : count + 1
}

function buildSchemaExprs(cols) {
  const hasTsNs = cols.has('timestamp_ns')
  const hasMode = cols.has('mode')
  const hasBeforeOut = cols.has('before_output')
  const hasAfterOut = cols.has('after_output')
  const hasBeforeText = cols.has('before_text')
  const hasAfterText = cols.has('after_text')
  const hasOutputs = hasBeforeOut && hasAfterOut
  const hasTexts = hasBeforeText && hasAfterText

  const tsNs = (alias) => (hasTsNs
    ? `COALESCE(${alias}.timestamp_ns, CAST(unixepoch(${alias}.timestamp) AS INTEGER) * 1000000000, 0)`
    : `COALESCE(CAST(unixepoch(${alias}.timestamp) AS INTEGER) * 1000000000, 0)`)

  const mode = (alias) => (hasMode ? `LOWER(COALESCE(${alias}.mode, 'active'))` : `'active'`)

  const effectiveBefore = (alias) => {
    const parts = []
    if (hasOutputs) {
      parts.push(`WHEN ${alias}.operation = 'rewrite-command' AND ${alias}.before_output IS NOT NULL AND ${alias}.after_output IS NOT NULL THEN ${alias}.before_output`)
    }
    if (hasTexts) {
      parts.push(`WHEN ${alias}.before_text IS NOT NULL AND ${alias}.after_text IS NOT NULL THEN ${alias}.before_text`)
    }
    return parts.length > 0 ? `CASE ${parts.join(' ')} ELSE NULL END` : 'NULL'
  }

  const effectiveAfter = (alias) => {
    const parts = []
    if (hasOutputs) {
      parts.push(`WHEN ${alias}.operation = 'rewrite-command' AND ${alias}.before_output IS NOT NULL AND ${alias}.after_output IS NOT NULL THEN ${alias}.after_output`)
    }
    if (hasTexts) {
      parts.push(`WHEN ${alias}.before_text IS NOT NULL AND ${alias}.after_text IS NOT NULL THEN ${alias}.after_text`)
    }
    return parts.length > 0 ? `CASE ${parts.join(' ')} ELSE NULL END` : 'NULL'
  }

  const textColumns = ['before_text', 'after_text', 'before_output', 'after_output']
    .filter((name) => cols.has(name))

  return {
    hasTsNs,
    hasMode,
    hasOutputs,
    hasTexts,
    tsNs,
    mode,
    effectiveBefore,
    effectiveAfter,
    textColumns,
  }
}

function getTableNames(db) {
  const rows = db.prepare("SELECT name FROM sqlite_master WHERE type = 'table'").all()
  return new Set(rows.map((r) => r.name))
}

function getTableColumns(db, tableName) {
  const rows = db.prepare(`PRAGMA table_info("${tableName}")`).all()
  return new Set(rows.map((r) => r.name))
}

function inferCwdFromDataDir(dataDir) {
  if (!dataDir) return undefined
  return basename(dataDir) === '.tokenless' ? dirname(dataDir) : undefined
}

function pad2(n) {
  return String(n).padStart(2, '0')
}

function startOfLocalDay(ms) {
  const d = new Date(ms)
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
}

function startOfIsoWeek(ms) {
  const d = new Date(startOfLocalDay(ms))
  const day = d.getDay() // 0 Sun .. 6 Sat
  const diff = day === 0 ? -6 : 1 - day
  d.setDate(d.getDate() + diff)
  return d.getTime()
}

function startOfLocalMonth(ms) {
  const d = new Date(ms)
  return new Date(d.getFullYear(), d.getMonth(), 1).getTime()
}

/** Build contiguous local-time trend buckets and return a key mapper. */
export function buildTrendBuckets(range, nowMs, earliestMs) {
  const buckets = []
  const nowDate = new Date(nowMs)
  let granularity = 'hour'
  let rangeStartMs = 0
  let rangeEndMs = nowMs + 1

  if (range === 'today') {
    granularity = 'hour'
    const dayStart = startOfLocalDay(nowMs)
    const currentHour = nowDate.getHours()
    rangeStartMs = dayStart
    rangeEndMs = dayStart + (currentHour + 1) * HOUR_MS
    for (let h = 0; h <= currentHour; h += 1) {
      const start = dayStart + h * HOUR_MS
      const end = start + HOUR_MS
      const key = `${nowDate.getFullYear()}-${pad2(nowDate.getMonth() + 1)}-${pad2(nowDate.getDate())}T${pad2(h)}`
      buckets.push({
        key,
        label: `${pad2(h)}:00`,
        startMs: start,
        endMs: end,
        beforeTokens: 0,
        afterTokens: 0,
        savedTokens: 0,
        callCount: 0,
      })
    }
    return { granularity, rangeStartMs, rangeEndMs, buckets }
  }

  if (range === '7d') {
    granularity = 'day'
    const todayStart = startOfLocalDay(nowMs)
    rangeStartMs = todayStart - 6 * DAY_MS
    const tomorrow = new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate() + 1).getTime()
    rangeEndMs = tomorrow
    for (let offset = 6; offset >= 0; offset -= 1) {
      const d = new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate() - offset)
      const next = new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate() - offset + 1)
      const key = `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`
      buckets.push({
        key,
        label: `${d.getMonth() + 1}/${d.getDate()}`,
        startMs: d.getTime(),
        endMs: next.getTime(),
        beforeTokens: 0,
        afterTokens: 0,
        savedTokens: 0,
        callCount: 0,
      })
    }
    return { granularity, rangeStartMs, rangeEndMs, buckets }
  }

  // 'all': choose week or month based on historical span.
  const effectiveStart = Number.isFinite(earliestMs) && earliestMs > 0 && earliestMs < nowMs
    ? earliestMs
    : nowMs
  const spanDays = (nowMs - effectiveStart) / DAY_MS
  if (spanDays <= 120) {
    granularity = 'week'
    let cursor = startOfIsoWeek(effectiveStart)
    const endWeek = startOfIsoWeek(nowMs)
    rangeStartMs = cursor
    while (cursor <= endWeek && buckets.length < 60) {
      const d = new Date(cursor)
      const next = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 7).getTime()
      const key = `W:${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`
      buckets.push({
        key,
        label: `${d.getMonth() + 1}/${d.getDate()}`,
        startMs: cursor,
        endMs: next,
        beforeTokens: 0,
        afterTokens: 0,
        savedTokens: 0,
        callCount: 0,
      })
      cursor = next
    }
    rangeEndMs = buckets.length > 0 ? buckets[buckets.length - 1].endMs : nowMs + 1
    return { granularity, rangeStartMs, rangeEndMs, buckets }
  }

  granularity = 'month'
  let cursorDate = new Date(startOfLocalMonth(effectiveStart))
  const endMonth = startOfLocalMonth(nowMs)
  rangeStartMs = cursorDate.getTime()
  while (cursorDate.getTime() <= endMonth && buckets.length < 120) {
    const start = cursorDate.getTime()
    const nextDate = new Date(cursorDate.getFullYear(), cursorDate.getMonth() + 1, 1)
    const key = `${cursorDate.getFullYear()}-${pad2(cursorDate.getMonth() + 1)}`
    buckets.push({
      key,
      label: `${cursorDate.getFullYear()}/${pad2(cursorDate.getMonth() + 1)}`,
      startMs: start,
      endMs: nextDate.getTime(),
      beforeTokens: 0,
      afterTokens: 0,
      savedTokens: 0,
      callCount: 0,
    })
    cursorDate = nextDate
  }
  rangeEndMs = buckets.length > 0 ? buckets[buckets.length - 1].endMs : nowMs + 1
  return { granularity, rangeStartMs, rangeEndMs, buckets }
}

function parseBucketKeyBounds(key) {
  if (typeof key !== 'string' || key.length === 0) return undefined
  let m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2})$/.exec(key)
  if (m) {
    const start = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), Number(m[4])).getTime()
    return [start, start + HOUR_MS]
  }
  m = /^W:(\d{4})-(\d{2})-(\d{2})$/.exec(key)
  if (m) {
    const y = Number(m[1])
    const mo = Number(m[2]) - 1
    const d = Number(m[3])
    return [new Date(y, mo, d).getTime(), new Date(y, mo, d + 7).getTime()]
  }
  m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(key)
  if (m) {
    const y = Number(m[1])
    const mo = Number(m[2]) - 1
    const d = Number(m[3])
    return [new Date(y, mo, d).getTime(), new Date(y, mo, d + 1).getTime()]
  }
  m = /^(\d{4})-(\d{2})$/.exec(key)
  if (m) {
    const y = Number(m[1])
    const mo = Number(m[2]) - 1
    return [new Date(y, mo, 1).getTime(), new Date(y, mo + 1, 1).getTime()]
  }
  return undefined
}

function findBucketIndex(buckets, timestampMs) {
  let lo = 0
  let hi = buckets.length - 1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    const b = buckets[mid]
    if (timestampMs < b.startMs) hi = mid - 1
    else if (timestampMs >= b.endMs) lo = mid + 1
    else return mid
  }
  return -1
}

/** Collapse ordered active rows of one database into deduplicated chains. */
function buildChains(rows, dbId) {
  const chains = []
  /** @type {Map<string, object>} */
  const openByToolUse = new Map()

  for (const row of rows) {
    const sessionKey = nonEmptyString(row.session_id) ?? UNSCOPED_SESSION_ID
    const toolUseId = nonEmptyString(row.tool_use_id)
    const pairKey = toolUseId && sessionKey !== UNSCOPED_SESSION_ID
      ? `${sessionKey}\u0000${toolUseId}`
      : undefined
    const tsMs = parseTimestampMs(row.timestamp, row.ts_ms)
    const beforeTokens = Number(row.before_tokens) || 0
    const afterTokens = Number(row.after_tokens) || 0
    const beforeBytes = Number(row.before_chars) || 0
    const afterBytes = Number(row.after_chars) || 0

    if (pairKey && row.linked_to_previous === 1 && openByToolUse.has(pairKey)) {
      const chain = openByToolUse.get(pairKey)
      chain.afterTokens = afterTokens
      chain.afterBytes = afterBytes
      chain.lastTimestampMs = Math.max(chain.lastTimestampMs, tsMs)
      chain.lastId = row.id
      chain.lastOperation = row.operation
      chain.stageCount += 1
      if (row.snippet_matched === 1) chain.snippetMatched = true
      if (afterTokens < beforeTokens) chain.savingRecordCount += 1
      if (row.has_text === 1) chain.hasText = true
      if (row.after_lines !== undefined) chain.afterLines = row.after_lines
      if (row.applied_operations) {
        for (const op of parseAppliedOperations(row.applied_operations)) {
          if (!chain.appliedOperations.includes(op)) chain.appliedOperations.push(op)
        }
      }
      continue
    }

    const chain = {
      dbId,
      recordKey: `${dbId}:${row.id}`,
      id: Number(row.id),
      lastId: Number(row.id),
      sessionId: sessionKey,
      toolUseId,
      operation: row.operation || 'compress-response',
      lastOperation: row.operation || 'compress-response',
      timestamp: row.timestamp || '',
      timestampMs: tsMs,
      lastTimestampMs: tsMs,
      beforeTokens,
      afterTokens,
      beforeBytes,
      afterBytes,
      stageCount: 1,
      savingRecordCount: afterTokens < beforeTokens ? 1 : 0,
      snippetMatched: row.snippet_matched === 1,
      hasText: row.has_text === 1,
      beforeLines: row.before_lines ?? 0,
      afterLines: row.after_lines ?? 0,
      preview: row.preview ?? '',
      contentType: row.content_type ?? undefined,
      appliedOperations: parseAppliedOperations(row.applied_operations),
      recoverability: row.recoverability ?? undefined,
    }
    chains.push(chain)
    if (pairKey) openByToolUse.set(pairKey, chain)
  }

  return chains
}

/** Query one database's active rows for dashboard aggregation without loading text blobs. */
async function readDbDashboardRows(
  desc,
  agentId,
  searchNeedle,
  rangeMinTsMs = 0,
  rangeMaxTsMs = 0,
  rowLimit = MAX_ROWS_PER_DB,
) {
  const limit = Number.isInteger(rowLimit) && rowLimit > 0 ? rowLimit : MAX_ROWS_PER_DB
  if (!desc.exists) return { status: 'missing', rows: [], dryRunCount: 0, minTsMs: 0, maxTsMs: 0, totalAgentRows: 0, otherAgentRows: 0, totalSavingRows: 0 }
  const { DatabaseSync } = await loadSqlite()
  let db
  try {
    db = new DatabaseSync(desc.realPath, { readOnly: true })
    try { db.exec('PRAGMA busy_timeout = 1500') } catch {}
    const tables = getTableNames(db)
    if (!tables.has('stats')) {
      return { status: 'empty', rows: [], dryRunCount: 0, minTsMs: 0, maxTsMs: 0, totalAgentRows: 0, otherAgentRows: 0, totalSavingRows: 0 }
    }
    const cols = getTableColumns(db, 'stats')
    if (!cols.has('id') || !cols.has('agent_id') || !cols.has('before_tokens') || !cols.has('after_tokens')) {
      return { status: 'error', error: 'stats table is missing required columns', rows: [], dryRunCount: 0, totalSavingRows: 0 }
    }
    const expr = buildSchemaExprs(cols)
    const countRow = db.prepare(`
      SELECT
        SUM(CASE WHEN agent_id = ? THEN 1 ELSE 0 END) AS agent_rows,
        SUM(CASE WHEN agent_id != ? THEN 1 ELSE 0 END) AS other_rows,
        SUM(CASE
          WHEN agent_id = ?
            AND ${expr.mode('stats')} NOT IN ('dry-run', 'dryrun')
            AND before_tokens > 0
            AND after_tokens < before_tokens
          THEN 1 ELSE 0
        END) AS saving_rows
      FROM stats
    `).get(agentId, agentId, agentId)

    const sessionExpr = cols.has('session_id') ? 'session_id' : 'NULL'
    const toolUseExpr = cols.has('tool_use_id') ? 'tool_use_id' : 'NULL'
    const operationExpr = cols.has('operation') ? 'operation' : "'compress-response'"
    const beforeCharsExpr = cols.has('before_chars') ? 'before_chars' : '0'
    const afterCharsExpr = cols.has('after_chars') ? 'after_chars' : '0'
    const hasLinkExpr = expr.textColumns.length > 0 && cols.has('session_id') && cols.has('tool_use_id')
      ? `CASE
          WHEN ordered.session_id IS NOT NULL AND ordered.session_id != ''
            AND ordered.tool_use_id IS NOT NULL AND ordered.tool_use_id != ''
            AND (${expr.effectiveAfter('prev')}) IS NOT NULL
            AND (${expr.effectiveAfter('prev')}) = (${expr.effectiveBefore('curr')})
          THEN 1 ELSE 0
        END`
      : '0'

    const params = [agentId]
    let snippetExpr = '0'
    if (searchNeedle && expr.textColumns.length > 0) {
      const checks = expr.textColumns.map((col) => `INSTR(LOWER(COALESCE(curr.${col}, '')), ?) > 0`)
      snippetExpr = `CASE WHEN ${checks.join(' OR ')} THEN 1 ELSE 0 END`
      for (let i = 0; i < checks.length; i += 1) params.push(searchNeedle)
    }

    const outerWhere = []
    if (rangeMinTsMs > 0) {
      outerWhere.push('ordered.ts_ns >= ?')
      params.push(BigInt(Math.trunc(rangeMinTsMs)) * 1_000_000n)
    }
    if (rangeMaxTsMs > 0) {
      outerWhere.push('ordered.ts_ns < ?')
      params.push(BigInt(Math.trunc(rangeMaxTsMs)) * 1_000_000n)
    }
    const outerWhereSql = outerWhere.length > 0 ? `WHERE ${outerWhere.join(' AND ')}` : ''

    const sql = `
      WITH active AS (
        SELECT
          id, timestamp,
          ${expr.tsNs('stats')} AS ts_ns,
          ${operationExpr} AS operation,
          ${sessionExpr} AS session_id,
          ${toolUseExpr} AS tool_use_id,
          ${beforeCharsExpr} AS before_chars,
          before_tokens,
          ${afterCharsExpr} AS after_chars,
          after_tokens
        FROM stats
        WHERE agent_id = ?
          AND ${expr.mode('stats')} NOT IN ('dry-run', 'dryrun')
      ),
      ordered AS (
        SELECT
          active.*,
          LAG(active.id) OVER (
            PARTITION BY active.session_id, active.tool_use_id
            ORDER BY active.ts_ns, active.id
          ) AS prev_id
        FROM active
      )
      SELECT
        ordered.id, ordered.timestamp, (ordered.ts_ns / 1000000) AS ts_ms, ordered.operation,
        ordered.session_id, ordered.tool_use_id,
        ordered.before_chars, ordered.before_tokens,
        ordered.after_chars, ordered.after_tokens,
        ${hasLinkExpr} AS linked_to_previous,
        ${snippetExpr} AS snippet_matched
      FROM ordered
      INNER JOIN stats AS curr ON curr.id = ordered.id
      LEFT JOIN stats AS prev ON prev.id = ordered.prev_id
      ${outerWhereSql}
      ORDER BY ordered.ts_ns DESC, ordered.id DESC
      LIMIT ${limit + 1}
    `
    const rows = db.prepare(sql).all(...params)
    const truncated = rows.length > limit
    if (truncated) rows.pop()
    rows.reverse()

    let dryRunCount = 0
    if (expr.hasMode) {
      const dryCond = ['agent_id = ?', `${expr.mode('stats')} IN ('dry-run', 'dryrun')`]
      const dryParams = [agentId]
      if (rangeMinTsMs > 0) {
        dryCond.push(`${expr.tsNs('stats')} >= ?`)
        dryParams.push(BigInt(Math.trunc(rangeMinTsMs)) * 1_000_000n)
      }
      if (rangeMaxTsMs > 0) {
        dryCond.push(`${expr.tsNs('stats')} < ?`)
        dryParams.push(BigInt(Math.trunc(rangeMaxTsMs)) * 1_000_000n)
      }
      const dryRow = db.prepare(`SELECT COUNT(*) AS cnt FROM stats WHERE ${dryCond.join(' AND ')}`).get(...dryParams)
      dryRunCount = Number(dryRow?.cnt) || 0
    }

    let minTsMs = Infinity
    let maxTsMs = 0
    for (const r of rows) {
      const ms = parseTimestampMs(r.timestamp, r.ts_ms)
      if (ms > 0) {
        if (ms < minTsMs) minTsMs = ms
        if (ms > maxTsMs) maxTsMs = ms
      }
    }
    return {
      status: 'ok',
      rows,
      dryRunCount,
      minTsMs: Number.isFinite(minTsMs) ? minTsMs : 0,
      maxTsMs,
      totalAgentRows: Number(countRow?.agent_rows) || 0,
      otherAgentRows: Number(countRow?.other_rows) || 0,
      totalSavingRows: Number(countRow?.saving_rows) || 0,
      truncated,
    }
  } catch (error) {
    return {
      status: 'error',
      error: error instanceof Error ? error.message : String(error),
      rows: [],
      dryRunCount: 0,
      totalAgentRows: 0,
      otherAgentRows: 0,
      totalSavingRows: 0,
    }
  } finally {
    try { db?.close() } catch {}
  }
}

/** Probe a stash.db file read-only without creating or mutating it. */
async function inspectStashDb(stashPath) {
  const id = fileIdentity(stashPath)
  const bytes = sqliteFileBytes(id.realPath)
  if (!id.exists) {
    return { path: id.path, realPath: id.realPath, exists: false, status: 'missing', bytes: 0, entries: 0 }
  }
  const { DatabaseSync } = await loadSqlite()
  let db
  try {
    db = new DatabaseSync(id.realPath, { readOnly: true })
    try { db.exec('PRAGMA busy_timeout = 1000') } catch {}
    const tables = getTableNames(db)
    let entries = 0
    const candidateTable = tables.has('stash') ? 'stash' : (tables.has('entries') ? 'entries' : undefined)
    if (candidateTable) {
      const row = db.prepare(`SELECT COUNT(*) AS cnt FROM "${candidateTable}"`).get()
      entries = Number(row?.cnt) || 0
    }
    return { path: id.path, realPath: id.realPath, exists: true, status: 'ok', bytes, entries }
  } catch (error) {
    return {
      path: id.path,
      realPath: id.realPath,
      exists: true,
      status: 'error',
      bytes,
      entries: 0,
      error: error instanceof Error ? error.message : String(error),
    }
  } finally {
    try { db?.close() } catch {}
  }
}

/** Create the stats, diagnostics, and cleanup store bound to the DSH host context. */
export function createStatsStore({
  ctx,
  config = {},
  env = process.env,
  pluginVersion = '0.9.9',
  workspaceRegistry,
  binaryManager,
  recovery,
  rpc,
  runtimeMetrics,
  dirs,
  maxRowsPerDb = MAX_ROWS_PER_DB,
  maxSessionDetailRows = MAX_SESSION_DETAIL_ROWS,
}) {
  const agentId = String(valueOr(config, 'agentId', DEFAULT_AGENT_ID))
  const includeDefaultHome = valueOr(config, 'includeDefaultHome', true) !== false
  /** @type {Map<string, { branch: string | undefined, expiresAt: number }>} */
  const branchCache = new Map()
  /** @type {Map<string, object>} */
  const dbIndex = new Map()

  function getCachedBranch(cwd) {
    if (!cwd || !isAbsolute(cwd)) return undefined
    const now = Date.now()
    const cached = branchCache.get(cwd)
    if (cached && cached.expiresAt > now) return cached.branch
    const branch = readGitBranch(cwd)
    branchCache.set(cwd, { branch, expiresAt: now + BRANCH_CACHE_TTL_MS })
    return branch
  }

  async function discover() {
    const overrides = resolveExplicitOverrides(config, env)
    /** @type {Map<string, object>} */
    const byKey = new Map()
    /** @type {Map<string, { title?: string, cwd?: string, createdAt?: number, updatedAt?: number }>} */
    const sessionMeta = new Map()
    /** @type {Map<string, string>} */
    const workspaceTitles = new Map()

    function addCandidate(statsPath, stashPath, source, extra = {}) {
      if (!statsPath || !isAbsolute(statsPath)) return
      const identity = fileIdentity(statsPath)
      const existing = byKey.get(identity.key)
      if (existing) {
        if (!existing.sources.includes(source)) existing.sources.push(source)
        if (!existing.cwd && extra.cwd) existing.cwd = extra.cwd
        if (!existing.workspaceTitle && extra.workspaceTitle) existing.workspaceTitle = extra.workspaceTitle
        return
      }
      const resolvedStash = stashPath
        ? resolve(stashPath)
        : (overrides.stashDb ?? join(dirname(identity.realPath), 'stash.db'))
      const desc = {
        dbId: makeDbId(identity.realPath),
        key: identity.key,
        path: identity.path,
        realPath: identity.realPath,
        stashPath: resolvedStash,
        dataDir: dirname(identity.realPath),
        exists: identity.exists,
        sources: [source],
        cwd: extra.cwd ?? inferCwdFromDataDir(dirname(identity.realPath)),
        workspaceTitle: extra.workspaceTitle,
      }
      byKey.set(identity.key, desc)
    }

    if (overrides.statsDb) {
      addCandidate(overrides.statsDb, overrides.stashDb, 'override-stats-db')
    }
    if (overrides.dataDir) {
      addCandidate(join(overrides.dataDir, 'stats.db'), overrides.stashDb, 'override-data-dir')
    }

    // DSH workspaceRegistry service (optional).
    try {
      const wsService = ctx?.get?.('workspaceRegistry')
      const rawList = typeof wsService?.list === 'function' ? await wsService.list() : []
      const items = Array.isArray(rawList) ? rawList : (Array.isArray(rawList?.items) ? rawList.items : [])
      for (const ws of items) {
        const wsPath = nonEmptyString(ws?.path)
        if (!wsPath || !isAbsolute(wsPath)) continue
        const resolvedWs = resolve(wsPath)
        const title = nonEmptyString(ws?.title) ?? nonEmptyString(ws?.name)
        if (title) workspaceTitles.set(resolvedWs, title)
        addCandidate(join(resolvedWs, '.tokenless', 'stats.db'), undefined, 'workspace', {
          cwd: resolvedWs,
          workspaceTitle: title,
        })
      }
    } catch {
      // Optional host service may be unavailable in headless profiles.
    }

    // DSH sessionPersistence service (optional).
    try {
      const spService = ctx?.get?.('sessionPersistence')
      const rawList = typeof spService?.list === 'function' ? await spService.list() : []
      const items = Array.isArray(rawList) ? rawList : []
      for (const snap of items) {
        const sid = nonEmptyString(snap?.id) ?? nonEmptyString(snap?.header?.id)
        const cwd = nonEmptyString(snap?.header?.cwd) ?? nonEmptyString(snap?.cwd)
        const resolvedCwd = cwd && isAbsolute(cwd) ? resolve(cwd) : undefined
        if (sid) {
          sessionMeta.set(sid, {
            title: nonEmptyString(snap?.title) ?? nonEmptyString(snap?.displayTitle) ?? nonEmptyString(snap?.header?.title),
            cwd: resolvedCwd,
            createdAt: Number.isFinite(snap?.createdAt) ? snap.createdAt : undefined,
            updatedAt: Number.isFinite(snap?.updatedAt) ? snap.updatedAt : undefined,
          })
        }
        if (resolvedCwd) {
          addCandidate(join(resolvedCwd, '.tokenless', 'stats.db'), undefined, 'session', {
            cwd: resolvedCwd,
            workspaceTitle: workspaceTitles.get(resolvedCwd),
          })
        }
      }
    } catch {
      // Optional host service may be unavailable.
    }

    // Persisted plugin workspace registry.
    if (workspaceRegistry) {
      for (const entry of workspaceRegistry.listDataDirs()) {
        addCandidate(join(entry.dataDir, 'stats.db'), undefined, 'observed', {
          cwd: entry.cwd,
          workspaceTitle: entry.cwd ? workspaceTitles.get(entry.cwd) : undefined,
        })
      }
      for (const [sid, entry] of workspaceRegistry.listSessions()) {
        if (!sessionMeta.has(sid)) {
          sessionMeta.set(sid, { cwd: entry.cwd })
        } else if (!sessionMeta.get(sid).cwd && entry.cwd) {
          sessionMeta.get(sid).cwd = entry.cwd
        }
      }
    }

    // Current working directory (only if inside a non-root directory).
    const cwd = nonEmptyString(config.cwd) ?? process.cwd()
    if (cwd && isAbsolute(cwd) && cwd !== dirname(cwd)) {
      addCandidate(join(cwd, '.tokenless', 'stats.db'), undefined, 'cwd', {
        cwd: resolve(cwd),
        workspaceTitle: workspaceTitles.get(resolve(cwd)),
      })
    }

    // Default ~/.tokenless/stats.db (strictly filtered by agent_id).
    if (includeDefaultHome) {
      const home = nonEmptyString(env.HOME) ?? nonEmptyString(env.USERPROFILE) ?? homedir()
      if (home && isAbsolute(home)) {
        addCandidate(join(home, '.tokenless', 'stats.db'), undefined, 'default-home', { cwd: undefined })
      }
    }

    const dbs = [...byKey.values()]
    dbIndex.clear()
    for (const desc of dbs) dbIndex.set(desc.dbId, desc)
    return { dbs, sessionMeta, workspaceTitles }
  }

  function formatConfigState() {
    const core = readTokenlessCoreConfig(env)
    return {
      agentId,
      responseCompressionEnabled: valueOr(config, 'responseCompressionEnabled', true) !== false,
      rtkEnabled: Boolean(runtimeMetrics?.rtkEnabled),
      coreCompressionEnabled: core.compressionEnabled,
      dryRun: core.compressionEnabled === false,
      statsEnabled: core.statsEnabled,
      coreConfigPath: core.path,
      coreConfigExists: core.exists,
      coreConfigError: core.parseError,
      statsRetentionDays: core.statsRetentionDays,
      statsTextRetentionDays: core.statsTextRetentionDays,
    }
  }

  async function queryDashboard(params = {}) {
    const nowMs = Number.isFinite(params.nowMs) ? params.nowMs : Date.now()
    const range = params.range === '7d' || params.range === 'all' ? params.range : 'today'
    const sort = params.sort === 'saved' ? 'saved' : 'recent'
    const bucketKey = nonEmptyString(params.bucketKey)
    const searchRaw = nonEmptyString(params.search)
    const searchNeedle = searchRaw ? searchRaw.toLowerCase() : undefined
    const offset = Number.isInteger(params.offset) && params.offset >= 0 ? params.offset : 0
    const limit = Number.isInteger(params.limit)
      ? Math.max(1, Math.min(MAX_PAGE_LIMIT, params.limit))
      : DEFAULT_PAGE_LIMIT
    const clientTitles = params.sessionTitles && typeof params.sessionTitles === 'object'
      ? params.sessionTitles
      : {}

    const { dbs, sessionMeta, workspaceTitles } = await discover()
    const dbErrors = []
    const allSavingChains = []
    let dryRunExcludedCount = 0
    let earliestSavingMs = Infinity
    let activeDbCount = 0
    let totalSavingRows = 0
    let truncated = false
    const rangeBounds = range === 'all' ? undefined : buildTrendBuckets(range, nowMs, nowMs)
    const rangeMinTsMs = rangeBounds ? rangeBounds.rangeStartMs : 0
    const rangeMaxTsMs = rangeBounds ? rangeBounds.rangeEndMs : 0

    const results = await Promise.all(
      dbs.map((desc) => readDbDashboardRows(desc, agentId, searchNeedle, rangeMinTsMs, rangeMaxTsMs, maxRowsPerDb)),
    )
    for (let i = 0; i < dbs.length; i += 1) {
      const desc = dbs[i]
      const res = results[i]
      if (res.status === 'error') {
        dbErrors.push({ dbId: desc.dbId, path: desc.path, message: res.error })
        continue
      }
      if (res.status === 'ok') activeDbCount += 1
      if (res.truncated) truncated = true
      totalSavingRows += res.totalSavingRows || 0
      dryRunExcludedCount += res.dryRunCount || 0
      const chains = buildChains(res.rows, desc.dbId)
      for (const chain of chains) {
        if (chain.beforeTokens <= 0 || chain.afterTokens >= chain.beforeTokens) continue
        chain.dbCwd = desc.cwd
        chain.dbWorkspaceTitle = desc.workspaceTitle
        allSavingChains.push(chain)
        if (chain.timestampMs > 0 && chain.timestampMs < earliestSavingMs) {
          earliestSavingMs = chain.timestampMs
        }
      }
    }

    const hasHistoricalRecords = allSavingChains.length > 0 || totalSavingRows > 0
    const trend = buildTrendBuckets(
      range,
      nowMs,
      Number.isFinite(earliestSavingMs) ? earliestSavingMs : nowMs,
    )

    const inRangeChains = []
    let beforeTokens = 0
    let afterTokens = 0
    let beforeBytes = 0
    let afterBytes = 0
    let recordCount = 0
    const byOperation = {}
    const toolCallKeys = new Set()
    let untaggedToolCalls = 0

    for (const chain of allSavingChains) {
      const inRange = range === 'all'
        ? true
        : (chain.timestampMs >= trend.rangeStartMs && chain.timestampMs < trend.rangeEndMs)
      if (!inRange) continue
      inRangeChains.push(chain)
      const saved = chain.beforeTokens - chain.afterTokens
      beforeTokens += chain.beforeTokens
      afterTokens += chain.afterTokens
      beforeBytes += chain.beforeBytes
      afterBytes += chain.afterBytes
      recordCount += chain.savingRecordCount
      byOperation[chain.operation] = (byOperation[chain.operation] || 0) + 1
      if (chain.toolUseId) {
        toolCallKeys.add(`${chain.dbId}\u0000${chain.sessionId}\u0000${chain.toolUseId}`)
      } else {
        untaggedToolCalls += 1
      }
      const idx = findBucketIndex(trend.buckets, chain.timestampMs)
      if (idx >= 0) {
        const b = trend.buckets[idx]
        b.beforeTokens += chain.beforeTokens
        b.afterTokens += chain.afterTokens
        b.savedTokens += saved
        b.callCount += 1
      }
    }

    const activeBucket = bucketKey ? trend.buckets.find((b) => b.key === bucketKey) : undefined
    const filteredChains = activeBucket
      ? inRangeChains.filter((c) => c.timestampMs >= activeBucket.startMs && c.timestampMs < activeBucket.endMs)
      : inRangeChains

    // Aggregate sessions.
    /** @type {Map<string, object>} */
    const sessionMap = new Map()
    for (const chain of filteredChains) {
      let s = sessionMap.get(chain.sessionId)
      if (!s) {
        const meta = sessionMeta.get(chain.sessionId)
        const cwd = meta?.cwd ?? chain.dbCwd
        const project = (cwd && workspaceTitles.get(cwd)) ?? chain.dbWorkspaceTitle ?? (cwd ? basename(cwd) : undefined)
        const liveTitle = typeof clientTitles[chain.sessionId] === 'string'
          ? nonEmptyString(clientTitles[chain.sessionId])
          : undefined
        s = {
          sessionId: chain.sessionId,
          unscoped: chain.sessionId === UNSCOPED_SESSION_ID,
          title: liveTitle ?? meta?.title ?? undefined,
          cwd,
          project,
          branch: cwd ? getCachedBranch(cwd) : undefined,
          lastActiveAt: 0,
          firstActiveAt: Infinity,
          callCount: 0,
          recordCount: 0,
          beforeTokens: 0,
          afterTokens: 0,
          savedTokens: 0,
          beforeBytes: 0,
          afterBytes: 0,
          savedBytes: 0,
          byOperation: {},
          snippetMatched: false,
        }
        sessionMap.set(chain.sessionId, s)
      }
      s.lastActiveAt = Math.max(s.lastActiveAt, chain.lastTimestampMs)
      if (chain.timestampMs > 0) s.firstActiveAt = Math.min(s.firstActiveAt, chain.timestampMs)
      s.callCount += 1
      s.recordCount += chain.savingRecordCount
      s.beforeTokens += chain.beforeTokens
      s.afterTokens += chain.afterTokens
      s.savedTokens += chain.beforeTokens - chain.afterTokens
      s.beforeBytes += chain.beforeBytes
      s.afterBytes += chain.afterBytes
      s.savedBytes += Math.max(0, chain.beforeBytes - chain.afterBytes)
      s.byOperation[chain.operation] = (s.byOperation[chain.operation] || 0) + 1
      if (chain.snippetMatched) s.snippetMatched = true
    }

    let sessions = [...sessionMap.values()].map((s) => ({
      sessionId: s.sessionId,
      unscoped: s.unscoped,
      title: s.title,
      cwd: s.cwd,
      project: s.project,
      branch: s.branch,
      lastActiveAt: s.lastActiveAt,
      firstActiveAt: Number.isFinite(s.firstActiveAt) ? s.firstActiveAt : 0,
      callCount: s.callCount,
      recordCount: s.recordCount,
      beforeTokens: s.beforeTokens,
      afterTokens: s.afterTokens,
      savedTokens: s.savedTokens,
      savingsRate: s.beforeTokens > 0 ? s.savedTokens / s.beforeTokens : 0,
      beforeBytes: s.beforeBytes,
      afterBytes: s.afterBytes,
      savedBytes: s.savedBytes,
      byOperation: s.byOperation,
      snippetMatched: s.snippetMatched,
    }))

    if (searchNeedle) {
      sessions = sessions.filter((s) => {
        if (s.snippetMatched) return true
        return [s.title, s.sessionId, s.project, s.branch, s.cwd]
          .some((field) => typeof field === 'string' && field.toLowerCase().includes(searchNeedle))
      })
    }

    sessions.sort((a, b) => {
      if (sort === 'saved') {
        return (b.savedTokens - a.savedTokens) || (b.lastActiveAt - a.lastActiveAt)
      }
      return (b.lastActiveAt - a.lastActiveAt) || (b.savedTokens - a.savedTokens)
    })

    const totalSessions = sessions.length
    const pageItems = sessions.slice(offset, offset + limit).map(({ snippetMatched: _m, ...rest }) => rest)

    const savedTokens = beforeTokens - afterTokens
    const savedBytes = Math.max(0, beforeBytes - afterBytes)
    const dedupToolCalls = toolCallKeys.size + untaggedToolCalls

    return {
      range,
      sort,
      bucketKey: activeBucket?.key,
      syncedAt: nowMs,
      overview: {
        savedTokens,
        beforeTokens,
        afterTokens,
        savingsRate: beforeTokens > 0 ? savedTokens / beforeTokens : 0,
        callCount: inRangeChains.length,
        dedupToolCalls,
        recordCount,
        beforeBytes,
        afterBytes,
        savedBytes,
        equivalent128k: savedTokens / CONTEXT_WINDOW_TOKENS,
        dryRunExcludedCount,
        byOperation,
      },
      trend: {
        granularity: trend.granularity,
        buckets: trend.buckets,
      },
      sessions: {
        items: pageItems,
        total: totalSessions,
        offset,
        limit,
        hasMore: offset + pageItems.length < totalSessions,
      },
      hasHistoricalRecords,
      scope: {
        agentId,
        discoveredCount: dbs.length,
        existingCount: activeDbCount,
        truncated,
        databases: dbs.filter((d) => d.exists).map((d) => ({
          dbId: d.dbId,
          path: d.path,
          sources: d.sources,
        })),
        errors: dbErrors,
      },
      configState: formatConfigState(),
      binaryStatus: binaryManager ? binaryManager.getStatus() : undefined,
      runtime: runtimeMetrics ? {
        lastCompressionAt: runtimeMetrics.lastCompressionAt,
        lastOperationAt: runtimeMetrics.lastOperationAt,
        lastError: runtimeMetrics.lastError,
        skippedNotReady: runtimeMetrics.skippedNotReady,
      } : undefined,
    }
  }

  /** Lazy-load the ordered optimization calls for a single session. */
  async function querySessionDetails(params = {}) {
    const sessionId = nonEmptyString(params.sessionId)
    if (!sessionId) {
      const err = new Error('sessionId is required')
      err.code = 'tokenless/bad-request'
      throw err
    }
    const nowMs = Number.isFinite(params.nowMs) ? params.nowMs : Date.now()
    const range = params.range === 'today' || params.range === '7d' || params.range === 'all'
      ? params.range
      : 'all'
    const bucketKey = nonEmptyString(params.bucketKey)
    const limit = Number.isInteger(params.limit) ? Math.max(1, Math.min(500, params.limit)) : 200

    const rangeStartEnd = (() => {
      if (range === 'today') {
        const t = buildTrendBuckets('today', nowMs, nowMs)
        return [t.rangeStartMs, t.rangeEndMs]
      }
      if (range === '7d') {
        const t = buildTrendBuckets('7d', nowMs, nowMs)
        return [t.rangeStartMs, t.rangeEndMs]
      }
      return undefined
    })()
    const bucketBounds = parseBucketKeyBounds(bucketKey)
    // Push only range bounds into SQL so linked chains spanning a bucket
    // boundary are assembled before bucket filtering, matching queryDashboard().
    const minTsMs = rangeStartEnd ? rangeStartEnd[0] : 0
    const maxTsMs = rangeStartEnd ? rangeStartEnd[1] : 0
    const detailLimit = Number.isInteger(maxSessionDetailRows) && maxSessionDetailRows > 0
      ? maxSessionDetailRows
      : MAX_SESSION_DETAIL_ROWS

    const { dbs } = await discover()
    const { DatabaseSync } = await loadSqlite()
    const allChains = []
    let truncated = false

    for (const desc of dbs) {
      if (!desc.exists) continue
      let db
      try {
        db = new DatabaseSync(desc.realPath, { readOnly: true })
        try { db.exec('PRAGMA busy_timeout = 1500') } catch {}
        const tables = getTableNames(db)
        if (!tables.has('stats')) continue
        const cols = getTableColumns(db, 'stats')
        if (!cols.has('id') || !cols.has('agent_id')) continue
        const expr = buildSchemaExprs(cols)
        const hasSessionCol = cols.has('session_id')
        const sessionWhere = !hasSessionCol
          ? (sessionId === UNSCOPED_SESSION_ID ? '1 = 1' : '1 = 0')
          : (sessionId === UNSCOPED_SESSION_ID
              ? "(session_id IS NULL OR session_id = '')"
              : 'session_id = ?')
        const sqlParams = hasSessionCol && sessionId !== UNSCOPED_SESSION_ID
          ? [agentId, sessionId]
          : [agentId]

        const effBefore = expr.effectiveBefore('curr')
        const effAfter = expr.effectiveAfter('curr')
        const previewSource = `COALESCE(${effBefore}, ${effAfter}, '')`
        const hasLinkExpr = expr.textColumns.length > 0 && hasSessionCol && cols.has('tool_use_id')
          ? `CASE
              WHEN ordered.session_id IS NOT NULL AND ordered.session_id != ''
                AND ordered.tool_use_id IS NOT NULL AND ordered.tool_use_id != ''
                AND (${expr.effectiveAfter('prev')}) IS NOT NULL
                AND (${expr.effectiveAfter('prev')}) = (${effBefore})
              THEN 1 ELSE 0
            END`
          : '0'

        const outerWhere = []
        if (minTsMs > 0) {
          outerWhere.push('ordered.ts_ns >= ?')
          sqlParams.push(BigInt(Math.trunc(minTsMs)) * 1_000_000n)
        }
        if (maxTsMs > 0) {
          outerWhere.push('ordered.ts_ns < ?')
          sqlParams.push(BigInt(Math.trunc(maxTsMs)) * 1_000_000n)
        }
        const outerWhereSql = outerWhere.length > 0 ? `WHERE ${outerWhere.join(' AND ')}` : ''

        const sql = `
          WITH active AS (
            SELECT
              id, timestamp,
              ${expr.tsNs('stats')} AS ts_ns,
              ${cols.has('operation') ? 'operation' : "'compress-response'"} AS operation,
              ${hasSessionCol ? 'session_id' : 'NULL'} AS session_id,
              ${cols.has('tool_use_id') ? 'tool_use_id' : 'NULL'} AS tool_use_id,
              ${cols.has('before_chars') ? 'before_chars' : '0'} AS before_chars,
              before_tokens,
              ${cols.has('after_chars') ? 'after_chars' : '0'} AS after_chars,
              after_tokens,
              ${cols.has('content_type') ? 'content_type' : 'NULL'} AS content_type,
              ${cols.has('applied_operations') ? 'applied_operations' : 'NULL'} AS applied_operations,
              ${cols.has('recoverability') ? 'recoverability' : 'NULL'} AS recoverability
            FROM stats
            WHERE agent_id = ?
              AND ${sessionWhere}
              AND ${expr.mode('stats')} NOT IN ('dry-run', 'dryrun')
          ),
          ordered AS (
            SELECT
              active.*,
              LAG(active.id) OVER (
                PARTITION BY active.tool_use_id
                ORDER BY active.ts_ns, active.id
              ) AS prev_id
            FROM active
          )
          SELECT
            ordered.id, ordered.timestamp, (ordered.ts_ns / 1000000) AS ts_ms,
            ordered.operation, ordered.session_id, ordered.tool_use_id,
            ordered.before_chars, ordered.before_tokens,
            ordered.after_chars, ordered.after_tokens,
            ordered.content_type, ordered.applied_operations, ordered.recoverability,
            ${hasLinkExpr} AS linked_to_previous,
            CASE WHEN (${effBefore}) IS NOT NULL OR (${effAfter}) IS NOT NULL THEN 1 ELSE 0 END AS has_text,
            ${formatLineCountExpr(effBefore)} AS before_lines,
            ${formatLineCountExpr(effAfter)} AS after_lines,
            substr(REPLACE(REPLACE(TRIM(${previewSource}), CHAR(13), ' '), CHAR(10), ' '), 1, 140) AS preview
          FROM ordered
          INNER JOIN stats AS curr ON curr.id = ordered.id
          LEFT JOIN stats AS prev ON prev.id = ordered.prev_id
          ${outerWhereSql}
          ORDER BY ordered.ts_ns DESC, ordered.id DESC
          LIMIT ${detailLimit + 1}
        `
        const rows = db.prepare(sql).all(...sqlParams)
        if (rows.length > detailLimit) {
          rows.pop()
          truncated = true
        }
        rows.reverse()
        const chains = buildChains(rows, desc.dbId)
        for (const chain of chains) {
          if (chain.beforeTokens <= 0 || chain.afterTokens >= chain.beforeTokens) continue
          allChains.push(chain)
        }
      } catch {
        // Individual DB error is already surfaced in dashboard scope/diagnostics.
      } finally {
        try { db?.close() } catch {}
      }
    }

    let filtered = allChains
    if (rangeStartEnd) {
      filtered = filtered.filter((c) => c.timestampMs >= rangeStartEnd[0] && c.timestampMs < rangeStartEnd[1])
    }
    if (bucketBounds) {
      filtered = filtered.filter((c) => c.timestampMs >= bucketBounds[0] && c.timestampMs < bucketBounds[1])
    }

    // Assign stable per-operation sequence numbers (oldest = #1), then return newest first.
    filtered.sort((a, b) => (a.timestampMs - b.timestampMs) || (a.id - b.id))
    const opCounters = {}
    let savedTokens = 0
    let savedBytes = 0
    const byOperation = {}
    const enriched = filtered.map((c) => {
      opCounters[c.operation] = (opCounters[c.operation] || 0) + 1
      byOperation[c.operation] = (byOperation[c.operation] || 0) + 1
      const saved = c.beforeTokens - c.afterTokens
      savedTokens += saved
      savedBytes += Math.max(0, c.beforeBytes - c.afterBytes)
      return {
        recordKey: c.recordKey,
        dbId: c.dbId,
        id: c.id,
        lastId: c.lastId,
        seqIndex: opCounters[c.operation],
        operation: c.operation,
        timestamp: c.timestamp,
        timestampMs: c.lastTimestampMs,
        beforeLines: c.beforeLines,
        afterLines: c.afterLines,
        beforeBytes: c.beforeBytes,
        afterBytes: c.afterBytes,
        beforeTokens: c.beforeTokens,
        afterTokens: c.afterTokens,
        savedTokens: saved,
        savingsRate: c.beforeTokens > 0 ? saved / c.beforeTokens : 0,
        preview: c.preview,
        strategy: c.appliedOperations.length > 0 ? c.appliedOperations.join(', ') : (c.contentType || c.operation),
        appliedOperations: c.appliedOperations,
        contentType: c.contentType,
        recoverability: c.recoverability,
        hasText: c.hasText,
        stageCount: c.stageCount,
      }
    })
    enriched.reverse()

    return {
      sessionId,
      savedTokens,
      savedBytes,
      byOperation,
      total: enriched.length,
      truncated,
      items: enriched.slice(0, limit),
    }
  }

  /** Fetch the full before/after text for one optimization record (or chain endpoints). */
  async function queryRecordDiff(params = {}) {
    const dbId = nonEmptyString(params.dbId)
    const id = Number(params.id)
    const lastId = params.lastId !== undefined ? Number(params.lastId) : id
    if (!dbId || !Number.isInteger(id) || id <= 0) {
      const err = new Error('dbId and positive integer id are required')
      err.code = 'tokenless/bad-request'
      throw err
    }
    if (!dbIndex.has(dbId)) await discover()
    const desc = dbIndex.get(dbId)
    if (!desc || !desc.exists) {
      const err = new Error('Statistics database not found')
      err.code = 'tokenless/not-found'
      throw err
    }
    const { DatabaseSync } = await loadSqlite()
    let db
    try {
      db = new DatabaseSync(desc.realPath, { readOnly: true })
      try { db.exec('PRAGMA busy_timeout = 1500') } catch {}
      const cols = getTableColumns(db, 'stats')
      const selectCols = [
        'id', 'timestamp', 'operation', 'agent_id', 'before_chars', 'before_tokens',
        'after_chars', 'after_tokens',
        ...(cols.has('timestamp_ns') ? ['(timestamp_ns / 1000000) AS ts_ms'] : ['NULL AS ts_ms']),
        ...[
          'session_id', 'tool_use_id', 'before_text', 'after_text',
          'before_output', 'after_output', 'mode', 'content_type', 'applied_operations',
          'recoverability', 'tokenizer_id',
        ].filter((c) => cols.has(c)),
      ]
      const first = db.prepare(`SELECT ${selectCols.join(', ')} FROM stats WHERE id = ? AND agent_id = ?`).get(id, agentId)
      if (!first) {
        const err = new Error('Record not found')
        err.code = 'tokenless/not-found'
        throw err
      }
      const last = Number.isInteger(lastId) && lastId !== id
        ? (db.prepare(`SELECT ${selectCols.join(', ')} FROM stats WHERE id = ? AND agent_id = ?`).get(lastId, agentId) ?? first)
        : first

      const pickBefore = (row) => (row.operation === 'rewrite-command' && typeof row.before_output === 'string' && typeof row.after_output === 'string'
        ? row.before_output
        : (typeof row.before_text === 'string' ? row.before_text : null))
      const pickAfter = (row) => (row.operation === 'rewrite-command' && typeof row.before_output === 'string' && typeof row.after_output === 'string'
        ? row.after_output
        : (typeof row.after_text === 'string' ? row.after_text : null))

      const beforeText = pickBefore(first)
      const afterText = pickAfter(last)
      const beforeTokens = Number(first.before_tokens) || 0
      const afterTokens = Number(last.after_tokens) || 0
      const beforeBytes = Number(first.before_chars) || (beforeText ? Buffer.byteLength(beforeText, 'utf8') : 0)
      const afterBytes = Number(last.after_chars) || (afterText ? Buffer.byteLength(afterText, 'utf8') : 0)
      const savedTokens = beforeTokens - afterTokens
      const appliedOperations = parseAppliedOperations(last.applied_operations ?? first.applied_operations)
      const commandPreview = first.operation === 'rewrite-command' && typeof first.before_text === 'string'
        ? first.before_text
        : undefined
      const firstLine = (commandPreview ?? beforeText ?? afterText ?? '')
        .split(/\r?\n/)
        .map((line) => line.trim())
        .find((line) => line.length > 0) ?? ''

      return {
        dbId,
        id: Number(first.id),
        lastId: Number(last.id),
        sessionId: nonEmptyString(first.session_id) ?? UNSCOPED_SESSION_ID,
        toolUseId: nonEmptyString(first.tool_use_id),
        operation: first.operation || 'compress-response',
        timestamp: last.timestamp || first.timestamp || '',
        timestampMs: parseTimestampMs(last.timestamp, last.ts_ms),
        summary: firstLine.slice(0, 160),
        command: commandPreview,
        strategy: appliedOperations.length > 0 ? appliedOperations.join(', ') : (first.content_type || first.operation),
        appliedOperations,
        contentType: first.content_type ?? undefined,
        recoverability: last.recoverability ?? first.recoverability ?? undefined,
        tokenizerId: last.tokenizer_id ?? first.tokenizer_id ?? undefined,
        beforeTokens,
        afterTokens,
        savedTokens,
        savingsRate: beforeTokens > 0 ? savedTokens / beforeTokens : 0,
        beforeBytes,
        afterBytes,
        savedBytes: Math.max(0, beforeBytes - afterBytes),
        beforeLines: countLinesJs(beforeText),
        afterLines: countLinesJs(afterText),
        beforeText,
        afterText,
        textTrimmed: beforeText === null,
        afterTextTrimmed: afterText === null,
        dbPath: desc.path,
      }
    } finally {
      try { db?.close() } catch {}
    }
  }

  /** Run read-only live checks covering binary, hooks, recovery, config, and storage. */
  async function queryDiagnostics() {
    const nowMs = Date.now()
    const binary = binaryManager ? await binaryManager.verifyLive() : { status: 'unsupported', verified: false }
    const recoveryStatus = recovery ? recovery.getStatus() : { available: false, mode: 'none', toolRegistered: false }
    const rpcStatus = rpc ? rpc.getStatus() : { registered: false, transport: 'none' }
    const cfg = formatConfigState()
    const { dbs } = await discover()

    const databaseReports = []
    let totalStatsBytes = 0
    let totalStashBytes = 0
    let totalAgentRecords = 0
    let totalOtherAgentRecords = 0
    let earliestMs = Infinity
    let latestMs = 0
    let dbErrorCount = 0

    for (const desc of dbs) {
      const statsBytes = sqliteFileBytes(desc.realPath)
      const stash = await inspectStashDb(desc.stashPath)
      const statsRead = desc.exists ? await readDbDashboardRows(desc, agentId, undefined) : { status: 'missing', totalAgentRows: 0, otherAgentRows: 0 }
      if (statsRead.status === 'error') dbErrorCount += 1
      totalStatsBytes += statsBytes
      totalStashBytes += stash.bytes
      totalAgentRecords += statsRead.totalAgentRows || 0
      totalOtherAgentRecords += statsRead.otherAgentRows || 0
      if (statsRead.minTsMs > 0 && statsRead.minTsMs < earliestMs) earliestMs = statsRead.minTsMs
      if (statsRead.maxTsMs > 0 && statsRead.maxTsMs > latestMs) latestMs = statsRead.maxTsMs
      databaseReports.push({
        dbId: desc.dbId,
        sources: desc.sources,
        statsPath: desc.path,
        statsExists: desc.exists,
        statsStatus: statsRead.status,
        statsBytes,
        statsError: statsRead.error,
        agentRecords: statsRead.totalAgentRows || 0,
        otherAgentRecords: statsRead.otherAgentRows || 0,
        stashPath: stash.path,
        stashExists: stash.exists,
        stashStatus: stash.status,
        stashBytes: stash.bytes,
        stashEntries: stash.entries,
        stashError: stash.error,
      })
    }

    const checks = []
    if (binary.status === 'ready' && binary.verified) {
      checks.push({
        id: 'binary',
        status: 'ok',
        value: `v${binary.cliVersion} (${binary.source === 'override' ? 'override' : 'bundled'})`,
        detail: binary.binaryPath,
      })
    } else if (binary.status === 'preparing') {
      checks.push({
        id: 'binary',
        status: 'info',
        value: 'preparing',
        detail: 'Extracting and verifying bundled Tokenless CLI in the background.',
      })
    } else {
      checks.push({
        id: 'binary',
        status: 'error',
        value: binary.status,
        detail: binary.verifyError || binary.error || 'Tokenless CLI binary is unavailable.',
        hint: binary.status === 'unsupported'
          ? 'This OS/architecture is not bundled. Install Tokenless manually and configure tokenlessBin.'
          : 'Click retry initialization, or verify cache directory write permissions and package integrity.',
      })
    }

    checks.push({
      id: 'lifecycle',
      status: runtimeMetrics?.hooksRegistered ? 'ok' : 'error',
      value: runtimeMetrics?.hooksRegistered ? 'connected' : 'disconnected',
      detail: `tools/post-execute${cfg.rtkEnabled ? ', tools/pre-execute' : ''}, shellEnv`,
    })

    checks.push({
      id: 'compression',
      status: !cfg.responseCompressionEnabled ? 'warn' : (cfg.dryRun ? 'warn' : 'ok'),
      value: !cfg.responseCompressionEnabled ? 'disabled' : (cfg.dryRun ? 'dry-run' : 'enabled'),
      detail: cfg.dryRun
        ? `Core compression_enabled is false (${cfg.coreConfigPath}). Outputs are measured without replacing.`
        : (cfg.responseCompressionEnabled ? 'Active for eligible tool outputs.' : 'Disabled by plugin responseCompressionEnabled config.'),
      hint: cfg.dryRun ? 'Set compression_enabled: true in ~/.tokenless/config.json or unset TOKENLESS_COMPRESSION_ENABLED=0.' : undefined,
    })

    checks.push({
      id: 'stats',
      status: cfg.statsEnabled ? 'ok' : 'warn',
      value: cfg.statsEnabled ? 'enabled' : 'disabled',
      detail: cfg.coreConfigError
        ? `Core config parse error: ${cfg.coreConfigError}`
        : (cfg.statsEnabled ? `Writing local stats under agent_id="${agentId}".` : 'Stats writing is disabled by Tokenless core config or env.'),
      hint: !cfg.statsEnabled ? 'Set stats_enabled: true in ~/.tokenless/config.json or unset TOKENLESS_STATS_ENABLED=0.' : undefined,
    })

    checks.push({
      id: 'recovery',
      status: recoveryStatus.available ? 'ok' : 'warn',
      value: recoveryStatus.available ? recoveryStatus.activeMethod.kind : 'unavailable',
      detail: recoveryStatus.activeMethod?.kind === 'tool'
        ? `Static host tool "${recoveryStatus.toolName}" registered (${recoveryStatus.trackedSessions} active sessions).`
        : (recoveryStatus.toolRegisterError || 'Only lossless compression runs while recovery is unavailable.'),
      hint: !recoveryStatus.available ? 'Ensure the bundled CLI is ready and ctx.tools.register is enabled.' : undefined,
    })

    checks.push({
      id: 'databases',
      status: dbErrorCount > 0 ? 'error' : (totalAgentRecords > 0 ? 'ok' : 'info'),
      value: `${databaseReports.filter((d) => d.statsExists).length} / ${databaseReports.length}`,
      detail: dbErrorCount > 0
        ? `${dbErrorCount} database(s) failed read-only check.`
        : `${totalAgentRecords} DSH record(s) across discovered databases (${totalOtherAgentRecords} other-agent record(s) isolated).`,
      hint: dbErrorCount > 0 ? 'Check file permissions or SQLite integrity for the failing stats.db path.' : undefined,
    })

    let overallStatus = 'ok'
    if (binary.status === 'preparing') overallStatus = 'preparing'
    else if (checks.some((c) => c.status === 'error')) overallStatus = 'error'
    else if (checks.some((c) => c.status === 'warn')) overallStatus = 'warn'

    const lastCompressionAt = runtimeMetrics?.lastCompressionAt
      ?? (latestMs > 0 ? latestMs : undefined)

    return {
      checkedAt: nowMs,
      overallStatus,
      pluginVersion,
      agentId,
      platform: binary.platform ?? process.platform,
      arch: binary.arch ?? process.arch,
      target: binary.target ?? `${process.platform}-${process.arch}`,
      nodeVersion: process.version,
      dshHome: dirs?.dshHome,
      binary,
      lifecycle: {
        hooksRegistered: Boolean(runtimeMetrics?.hooksRegistered),
        rpcRegistered: rpcStatus.registered,
        rpcTransport: rpcStatus.transport,
        rpcPath: rpcStatus.path,
        lastOperationAt: runtimeMetrics?.lastOperationAt,
        lastCompressionAt,
        lastError: runtimeMetrics?.lastError,
        skippedNotReady: runtimeMetrics?.skippedNotReady ?? 0,
      },
      configState: cfg,
      recovery: recoveryStatus,
      storage: {
        totalBytes: totalStatsBytes + totalStashBytes,
        statsBytes: totalStatsBytes,
        stashBytes: totalStashBytes,
        agentRecords: totalAgentRecords,
        otherAgentRecords: totalOtherAgentRecords,
        earliestAt: Number.isFinite(earliestMs) ? earliestMs : undefined,
        latestAt: latestMs > 0 ? latestMs : undefined,
        databases: databaseReports,
      },
      checks,
    }
  }

  function readClearEpoch(db, tables) {
    if (!tables.has('stats_maintenance')) return 0
    const cols = getTableColumns(db, 'stats_maintenance')
    if (!cols.has('clear_epoch')) return 0
    const row = db.prepare('SELECT clear_epoch FROM stats_maintenance WHERE singleton = 1').get()
    const val = Number(row?.clear_epoch)
    return Number.isSafeInteger(val) && val >= 0 ? val : 0
  }

  function validateCleanupAction(action) {
    if (!CLEANUP_ACTIONS.includes(action)) {
      const err = new Error(`Unsupported cleanup action: ${String(action)}`)
      err.code = 'tokenless/bad-request'
      throw err
    }
  }

  function isTimedCleanupAction(action) {
    return action === 'trim-text-30d' || action === 'delete-30d' || action === 'delete-90d'
  }

  function cleanupCutoffNs(action, nowMs) {
    if (action === 'trim-text-30d' || action === 'delete-30d') {
      return BigInt(Math.trunc(nowMs - 30 * DAY_MS)) * 1_000_000n
    }
    if (action === 'delete-90d') {
      return BigInt(Math.trunc(nowMs - 90 * DAY_MS)) * 1_000_000n
    }
    return undefined
  }

  /** Preview the exact agent-scoped impact of a cleanup action (read-only). */
  async function previewStorageCleanup(params = {}) {
    const action = params.action
    validateCleanupAction(action)
    const nowMs = Number.isFinite(params.nowMs) ? params.nowMs : Date.now()
    const cutoffNs = cleanupCutoffNs(action, nowMs)
    const isTrim = action === 'trim-text-30d' || action === 'trim-text-all'
    const { dbs } = await discover()
    const { DatabaseSync } = await loadSqlite()

    let affectedRows = 0
    let estimatedReclaimBytes = 0
    let otherAgentRows = 0
    const affectedDbs = []
    const skippedDbs = []

    for (const desc of dbs) {
      if (!desc.exists) continue
      let db
      try {
        db = new DatabaseSync(desc.realPath, { readOnly: true })
        try { db.exec('PRAGMA busy_timeout = 1500') } catch {}
        const tables = getTableNames(db)
        if (!tables.has('stats')) continue
        const cols = getTableColumns(db, 'stats')
        const expr = buildSchemaExprs(cols)
        // Read clear_epoch before MAX(id) so a concurrent CLI reset yields a stale
        // lower epoch (fail-safe skip) rather than pairing a pre-reset maxRowId
        // with the post-reset epoch.
        const clearEpoch = readClearEpoch(db, tables)

        const otherRow = db.prepare('SELECT COUNT(*) AS cnt FROM stats WHERE agent_id != ?').get(agentId)
        otherAgentRows += Number(otherRow?.cnt) || 0

        const conditions = ['agent_id = ?']
        const sqlParams = [agentId]
        if (cutoffNs !== undefined) {
          conditions.push(`${expr.tsNs('stats')} < ?`)
          sqlParams.push(cutoffNs)
        }
        if (isTrim) {
          if (expr.textColumns.length === 0) continue
          conditions.push(`(${expr.textColumns.map((c) => `${c} IS NOT NULL`).join(' OR ')})`)
        }
        const bytesExpr = expr.textColumns.length > 0
          ? expr.textColumns.map((c) => `COALESCE(LENGTH(CAST(${c} AS BLOB)), 0)`).join(' + ')
          : '0'
        const row = db.prepare(`
          SELECT COUNT(*) AS cnt, COALESCE(SUM(${bytesExpr}), 0) AS bytes, MAX(id) AS max_id
          FROM stats
          WHERE ${conditions.join(' AND ')}
        `).get(...sqlParams)
        const cnt = Number(row?.cnt) || 0
        const bytes = Number(row?.bytes) || 0
        if (cnt > 0) {
          let maxRetrieveId
          if (!isTrim && tables.has('retrieve_events')) {
            const retCols = getTableColumns(db, 'retrieve_events')
            if (retCols.has('agent_id') && retCols.has('id')) {
              const retExpr = buildSchemaExprs(retCols)
              const retCond = ['agent_id = ?']
              const retParams = [agentId]
              if (cutoffNs !== undefined && retCols.has('timestamp')) {
                retCond.push(`${retExpr.tsNs('retrieve_events')} < ?`)
                retParams.push(cutoffNs)
              }
              const retRow = db.prepare(`
                SELECT MAX(id) AS max_id FROM retrieve_events WHERE ${retCond.join(' AND ')}
              `).get(...retParams)
              if (retRow?.max_id !== null && retRow?.max_id !== undefined) {
                maxRetrieveId = Number(retRow.max_id)
              }
            }
          }
          affectedRows += cnt
          estimatedReclaimBytes += bytes
          affectedDbs.push({
            dbId: desc.dbId,
            path: desc.path,
            rows: cnt,
            bytes,
            maxRowId: Number(row.max_id),
            clearEpoch,
            ...(maxRetrieveId !== undefined ? { maxRetrieveId } : {}),
          })
        }
      } catch (error) {
        skippedDbs.push({ dbId: desc.dbId, path: desc.path, reason: error instanceof Error ? error.message : String(error) })
      } finally {
        try { db?.close() } catch {}
      }
    }

    return {
      action,
      agentId,
      isTrim,
      cutoffAt: cutoffNs !== undefined ? Number(cutoffNs / 1_000_000n) : undefined,
      affectedRows,
      estimatedReclaimBytes,
      otherAgentRows,
      affectedDbs,
      skippedDbs,
      preservesStash: true,
      preservesOtherAgents: true,
      preservesStatsMetrics: isTrim,
    }
  }

  /** Execute an agent-scoped storage cleanup inside a transaction per database. */
  async function executeStorageCleanup(params = {}) {
    const action = params.action
    validateCleanupAction(action)
    if (params.confirm !== true) {
      const err = new Error('Storage cleanup requires explicit confirm: true')
      err.code = 'tokenless/confirmation-required'
      throw err
    }
    if (!Array.isArray(params.targets)) {
      const err = new Error('Storage cleanup requires previewed targets')
      err.code = 'tokenless/bad-request'
      throw err
    }
    /** @type {Map<string, { maxRowId: number, clearEpoch: number, maxRetrieveId?: number }>} */
    const targetMap = new Map()
    for (const item of params.targets) {
      const dbId = nonEmptyString(item?.dbId)
      const maxRowId = item?.maxRowId
      const clearEpoch = item?.clearEpoch
      const maxRetrieveId = item?.maxRetrieveId
      if (
        !dbId
        || !Number.isSafeInteger(maxRowId) || maxRowId < 0
        || !Number.isSafeInteger(clearEpoch) || clearEpoch < 0
        || (maxRetrieveId !== undefined && (!Number.isSafeInteger(maxRetrieveId) || maxRetrieveId < 0))
      ) {
        const err = new Error('Invalid storage cleanup target entry')
        err.code = 'tokenless/bad-request'
        throw err
      }
      const prev = targetMap.get(dbId)
      if (!prev) {
        targetMap.set(dbId, { maxRowId, clearEpoch, maxRetrieveId })
      } else {
        if (prev.clearEpoch !== clearEpoch) {
          const err = new Error('Conflicting clearEpoch for duplicate storage cleanup target')
          err.code = 'tokenless/bad-request'
          throw err
        }
        targetMap.set(dbId, {
          maxRowId: Math.min(prev.maxRowId, maxRowId),
          clearEpoch,
          maxRetrieveId: prev.maxRetrieveId !== undefined && maxRetrieveId !== undefined
            ? Math.min(prev.maxRetrieveId, maxRetrieveId)
            : undefined,
        })
      }
    }
    let cutoffNs
    if (isTimedCleanupAction(action)) {
      if (typeof params.cutoffAt !== 'number' || !Number.isFinite(params.cutoffAt)) {
        const err = new Error(`Storage cleanup action "${action}" requires previewed cutoffAt`)
        err.code = 'tokenless/bad-request'
        throw err
      }
      cutoffNs = BigInt(Math.trunc(params.cutoffAt)) * 1_000_000n
    }
    const isTrim = action === 'trim-text-30d' || action === 'trim-text-all'
    const { dbs } = await discover()
    const byDbId = new Map(dbs.map((d) => [d.dbId, d]))
    const { DatabaseSync } = await loadSqlite()

    let updatedRows = 0
    let deletedRows = 0
    let deletedArtifacts = 0
    let deletedRetrieveEvents = 0
    const processedDbs = []
    const skippedDbs = []

    for (const [dbId, target] of targetMap) {
      const desc = byDbId.get(dbId)
      if (!desc || !desc.exists) {
        skippedDbs.push({ dbId, path: desc?.path, reason: 'Database no longer exists or is outside discovered scope' })
        continue
      }
      try {
        accessSync(desc.realPath, constants.W_OK)
      } catch {
        skippedDbs.push({ dbId: desc.dbId, path: desc.path, reason: 'Database file is not writable' })
        continue
      }
      const beforeSize = sqliteFileBytes(desc.realPath)
      let db
      let inTx = false
      try {
        db = new DatabaseSync(desc.realPath)
        db.exec('PRAGMA busy_timeout = 3000')
        const tables = getTableNames(db)
        if (!tables.has('stats')) continue
        const cols = getTableColumns(db, 'stats')
        const expr = buildSchemaExprs(cols)

        const conditions = ['agent_id = ?', 'id <= ?']
        const sqlParams = [agentId, target.maxRowId]
        if (cutoffNs !== undefined) {
          conditions.push(`${expr.tsNs('stats')} < ?`)
          sqlParams.push(cutoffNs)
        }

        db.exec('BEGIN IMMEDIATE')
        inTx = true
        const txTables = getTableNames(db)
        if (readClearEpoch(db, txTables) !== target.clearEpoch) {
          db.exec('COMMIT')
          inTx = false
          skippedDbs.push({
            dbId: desc.dbId,
            path: desc.path,
            reason: 'Database was reset after preview; refresh cleanup preview before retrying',
          })
          continue
        }
        let changed = 0
        if (isTrim) {
          if (expr.textColumns.length > 0) {
            const setClause = expr.textColumns.map((c) => `${c} = NULL`).join(', ')
            const nonNull = expr.textColumns.map((c) => `${c} IS NOT NULL`).join(' OR ')
            const info = db.prepare(`UPDATE stats SET ${setClause} WHERE ${conditions.join(' AND ')} AND (${nonNull})`).run(...sqlParams)
            changed = Number(info.changes) || 0
            updatedRows += changed
          }
        } else {
          if (txTables.has('compression_artifacts')) {
            const artInfo = db.prepare(
              `DELETE FROM compression_artifacts WHERE stats_id IN (SELECT id FROM stats WHERE ${conditions.join(' AND ')})`,
            ).run(...sqlParams)
            deletedArtifacts += Number(artInfo.changes) || 0
          }
          const info = db.prepare(`DELETE FROM stats WHERE ${conditions.join(' AND ')}`).run(...sqlParams)
          changed = Number(info.changes) || 0
          deletedRows += changed
          if (target.maxRetrieveId !== undefined && txTables.has('retrieve_events')) {
            const retCols = getTableColumns(db, 'retrieve_events')
            if (retCols.has('agent_id') && retCols.has('id')) {
              const retExpr = buildSchemaExprs(retCols)
              const retCond = ['agent_id = ?', 'id <= ?']
              const retParams = [agentId, target.maxRetrieveId]
              if (cutoffNs !== undefined && retCols.has('timestamp')) {
                retCond.push(`${retExpr.tsNs('retrieve_events')} < ?`)
                retParams.push(cutoffNs)
              }
              const retInfo = db.prepare(`DELETE FROM retrieve_events WHERE ${retCond.join(' AND ')}`).run(...retParams)
              deletedRetrieveEvents += Number(retInfo.changes) || 0
            }
          }
        }
        db.exec('COMMIT')
        inTx = false

        if (changed > 0) {
          try { db.exec('PRAGMA wal_checkpoint(TRUNCATE)') } catch {}
          try { db.exec('VACUUM') } catch {}
        }
        const afterSize = sqliteFileBytes(desc.realPath)
        processedDbs.push({
          dbId: desc.dbId,
          path: desc.path,
          changedRows: changed,
          reclaimedBytes: Math.max(0, beforeSize - afterSize),
        })
      } catch (error) {
        if (inTx) {
          try { db?.exec('ROLLBACK') } catch {}
        }
        skippedDbs.push({ dbId: desc.dbId, path: desc.path, reason: error instanceof Error ? error.message : String(error) })
      } finally {
        try { db?.close() } catch {}
      }
    }

    return {
      action,
      agentId,
      updatedRows,
      deletedRows,
      deletedArtifacts,
      deletedRetrieveEvents,
      processedDbs,
      skippedDbs,
    }
  }

  return {
    discover,
    queryDashboard,
    querySessionDetails,
    queryRecordDiff,
    queryDiagnostics,
    previewStorageCleanup,
    executeStorageCleanup,
  }
}
