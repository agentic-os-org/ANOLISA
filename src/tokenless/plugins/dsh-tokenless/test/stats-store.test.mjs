import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync, symlinkSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { afterEach, describe, it } from 'node:test'
import { buildDiffSummary, buildMarkdownReport } from '../src/client/format.js'
import { createWorkspaceRegistry, readGitBranch } from '../src/host/paths.js'
import { buildTrendBuckets, createStatsStore } from '../src/host/stats-store.js'
import { createMockCordis } from './helpers.mjs'

const tempDirs = []
function makeTemp(prefix = 'tl-stats-') {
  const dir = mkdtempSync(join(tmpdir(), prefix))
  tempDirs.push(dir)
  return dir
}

afterEach(() => {
  while (tempDirs.length > 0) rmSync(tempDirs.pop(), { recursive: true, force: true })
})

function initFullStatsDb(dbPath) {
  mkdirSync(join(dbPath, '..'), { recursive: true })
  const db = new DatabaseSync(dbPath)
  db.exec(`
    CREATE TABLE stats (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      timestamp TEXT NOT NULL,
      timestamp_ns INTEGER,
      operation TEXT NOT NULL,
      agent_id TEXT NOT NULL,
      source_pid INTEGER,
      session_id TEXT,
      tool_use_id TEXT,
      before_chars INTEGER NOT NULL,
      before_tokens INTEGER NOT NULL,
      after_chars INTEGER NOT NULL,
      after_tokens INTEGER NOT NULL,
      before_text TEXT,
      after_text TEXT,
      before_output TEXT,
      after_output TEXT,
      mode TEXT,
      stash_writes INTEGER DEFAULT 0,
      stash_errors INTEGER DEFAULT 0,
      stash_size INTEGER DEFAULT 0,
      content_type TEXT,
      applied_operations TEXT,
      recoverability TEXT,
      tokenizer_id TEXT
    );
    CREATE TABLE compression_artifacts (
      stats_id INTEGER NOT NULL,
      hash TEXT NOT NULL,
      compressor_id TEXT,
      emitted INTEGER
    );
    CREATE TABLE retrieve_events (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      timestamp TEXT NOT NULL,
      timestamp_ns INTEGER,
      hash TEXT NOT NULL,
      outcome TEXT NOT NULL,
      source TEXT NOT NULL,
      payload_tokens INTEGER,
      agent_id TEXT,
      session_id TEXT,
      tool_use_id TEXT
    );
  `)
  return db
}

function insertRow(db, row) {
  const ts = new Date(row.ms).toISOString()
  const tsNs = row.omitNs ? null : BigInt(row.ms) * 1_000_000n
  const stmt = db.prepare(`
    INSERT INTO stats (
      timestamp, timestamp_ns, operation, agent_id, session_id, tool_use_id,
      before_chars, before_tokens, after_chars, after_tokens,
      before_text, after_text, before_output, after_output,
      mode, content_type, applied_operations, recoverability
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
  `)
  const info = stmt.run(
    ts, tsNs, row.operation ?? 'compress-response', row.agentId ?? 'dsh',
    row.sessionId ?? null, row.toolUseId ?? null,
    row.beforeChars ?? 0, row.beforeTokens, row.afterChars ?? 0, row.afterTokens,
    row.beforeText ?? null, row.afterText ?? null, row.beforeOutput ?? null, row.afterOutput ?? null,
    row.mode === undefined ? 'active' : row.mode,
    row.contentType ?? 'plain_text',
    row.appliedOperations ? JSON.stringify(row.appliedOperations) : null,
    row.recoverability ?? 'retrievable',
  )
  return Number(info.lastInsertRowid)
}

describe('stats-store', () => {
  it('deduplicates symlinked DBs, isolates agent_id, excludes dry-run/no-savings, links chains, and computes weighted rate', async () => {
    const now = new Date(2026, 5, 15, 14, 30, 0).getTime()
    const ws1 = makeTemp('tl-ws1-')
    const ws2 = makeTemp('tl-ws2-')
    const ws1Link = join(makeTemp('tl-link-'), 'ws1-alias')
    symlinkSync(ws1, ws1Link)
    const missingWs = makeTemp('tl-missing-')
    const fakeHome = makeTemp('tl-home-')

    mkdirSync(join(ws1, '.git'), { recursive: true })
    writeFileSync(join(ws1, '.git', 'HEAD'), 'ref: refs/heads/feature/stats\n')
    assert.equal(readGitBranch(ws1), 'feature/stats')

    // Worktree .git file pointer.
    const realGit = makeTemp('tl-gitdir-')
    writeFileSync(join(realGit, 'HEAD'), 'abcdef1234567890abcdef1234567890abcdef12\n')
    writeFileSync(join(ws2, '.git'), `gitdir: ${realGit}\n`)
    assert.equal(readGitBranch(ws2), 'abcdef1')

    const db1 = initFullStatsDb(join(ws1, '.tokenless', 'stats.db'))
    // Two linked stages on same (session_id, tool_use_id): 1000 -> 400 -> 100.
    // Should collapse to single chain 1000 -> 100 (saved 900, NOT 600 + 300 with before 1400).
    const s1 = insertRow(db1, {
      ms: now - 10 * 60_000,
      sessionId: 's-alpha',
      toolUseId: 't-1',
      beforeChars: 4000,
      beforeTokens: 1000,
      afterChars: 1600,
      afterTokens: 400,
      beforeText: 'raw line 1\nraw line 2\nunique-needle-xyz\n',
      afterText: 'mid line 1\n',
      appliedOperations: ['terminal_cleanup'],
    })
    const s2 = insertRow(db1, {
      ms: now - 9 * 60_000,
      sessionId: 's-alpha',
      toolUseId: 't-1',
      beforeChars: 1600,
      beforeTokens: 400,
      afterChars: 400,
      afterTokens: 100,
      beforeText: 'mid line 1\n',
      afterText: 'final\n',
      appliedOperations: ['build_log_reduction'],
    })
    // Unequal weight record: 100 -> 50 (50% saved).
    // Weighted rate = (900 + 50) / (1000 + 100) = 950 / 1100 = 0.8636..., NOT avg(0.9, 0.5) = 0.7.
    insertRow(db1, {
      ms: now - 5 * 60_000,
      sessionId: 's-alpha',
      toolUseId: 't-2',
      beforeChars: 400,
      beforeTokens: 100,
      afterChars: 200,
      afterTokens: 50,
      beforeText: 'small',
      afterText: 'sm',
    })
    // Dry-run records (both spellings) must be excluded.
    insertRow(db1, { ms: now - 4 * 60_000, sessionId: 's-alpha', beforeTokens: 500, afterTokens: 50, mode: 'dry-run' })
    insertRow(db1, { ms: now - 3 * 60_000, sessionId: 's-alpha', beforeTokens: 500, afterTokens: 50, mode: 'dryrun' })
    // No-savings row must be excluded.
    insertRow(db1, { ms: now - 2 * 60_000, sessionId: 's-alpha', beforeTokens: 100, afterTokens: 100 })
    // Other agent must be excluded.
    insertRow(db1, { ms: now - 2 * 60_000, agentId: 'claude-code', sessionId: 's-other', beforeTokens: 9000, afterTokens: 10 })
    // Artifacts & retrieve events.
    db1.prepare('INSERT INTO compression_artifacts VALUES (?, ?, ?, ?)').run(s1, 'aaaaaaaaaaaaaaaaaaaaaaaa', 'ccr', 1)
    db1.prepare('INSERT INTO retrieve_events (timestamp, timestamp_ns, hash, outcome, source, agent_id) VALUES (?, ?, ?, ?, ?, ?)').run(
      new Date(now).toISOString(), BigInt(now) * 1_000_000n, 'aaaaaaaaaaaaaaaaaaaaaaaa', 'hit', 'tool', 'dsh',
    )
    db1.prepare('INSERT INTO retrieve_events (timestamp, timestamp_ns, hash, outcome, source, agent_id) VALUES (?, ?, ?, ?, ?, ?)').run(
      new Date(now).toISOString(), BigInt(now) * 1_000_000n, 'bbbbbbbbbbbbbbbbbbbbbbbb', 'hit', 'tool', 'claude-code',
    )
    db1.close()

    // Stash DB in ws1 (must remain intact after cleanup).
    const stashPath = join(ws1, '.tokenless', 'stash.db')
    const stashDb = new DatabaseSync(stashPath)
    stashDb.exec('CREATE TABLE stash (hash TEXT PRIMARY KEY, payload BLOB);')
    stashDb.prepare('INSERT INTO stash VALUES (?, ?)').run('aaaaaaaaaaaaaaaaaaaaaaaa', Buffer.from('original'))
    stashDb.close()

    // Second workspace: RTK minimal schema (no timestamp_ns, no mode, NULL-less).
    mkdirSync(join(ws2, '.tokenless'), { recursive: true })
    const db2 = new DatabaseSync(join(ws2, '.tokenless', 'stats.db'))
    db2.exec(`
      CREATE TABLE stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        operation TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        session_id TEXT,
        tool_use_id TEXT,
        before_chars INTEGER NOT NULL,
        before_tokens INTEGER NOT NULL,
        after_chars INTEGER NOT NULL,
        after_tokens INTEGER NOT NULL,
        before_text TEXT,
        after_text TEXT
      );
    `)
    db2.prepare(`
      INSERT INTO stats (timestamp, operation, agent_id, session_id, tool_use_id, before_chars, before_tokens, after_chars, after_tokens, before_text, after_text)
      VALUES (?, 'rewrite-command', 'dsh', 's-beta', 'tb-1', 200, 100, 100, 40, 'On branch main\\n', 'main')
    `).run(new Date(now - 2 * 24 * 3600_000).toISOString())
    db2.close()

    const host = createMockCordis({
      workspaces: [
        { path: ws1, title: 'Alpha Project' },
        { path: ws1Link, title: 'Alpha Symlink' },
        { path: ws2, title: 'Beta Project' },
        { path: missingWs, title: 'Missing Project' },
      ],
      sessions: [
        { id: 's-alpha', title: 'Fix build failure', header: { cwd: ws1 } },
      ],
    })
    const reg = createWorkspaceRegistry(join(makeTemp('tl-reg-'), 'workspaces'))
    const store = createStatsStore({
      ctx: host.ctx,
      env: { HOME: fakeHome },
      config: { cwd: ws1 },
      workspaceRegistry: reg,
      binaryManager: {
        getStatus: () => ({ status: 'ready', cliVersion: '0.9.9', rtkVersion: '0.49.0', source: 'bundled', binaryPath: '/x' }),
        verifyLive: async () => ({ status: 'ready', verified: true, cliVersion: '0.9.9', rtkVersion: '0.49.0', source: 'bundled', binaryPath: '/x' }),
      },
      recovery: { getStatus: () => ({ available: true, activeMethod: { kind: 'tool', name: 'tokenless_retrieve' }, toolName: 'tokenless_retrieve', toolRegistered: true, trackedSessions: 1 }) },
      rpc: { getStatus: () => ({ registered: true, transport: 'connection.fetch', path: '/api/tokenless/rpc' }) },
      runtimeMetrics: { hooksRegistered: true, rtkEnabled: false },
    })

    // Today dashboard (ws1 only; symlink deduplicated!).
    const today = await store.queryDashboard({ range: 'today', nowMs: now })
    assert.equal(today.scope.existingCount, 2)
    assert.equal(today.overview.beforeTokens, 1100)
    assert.equal(today.overview.afterTokens, 150)
    assert.equal(today.overview.savedTokens, 950)
    assert.ok(Math.abs(today.overview.savingsRate - 950 / 1100) < 1e-9)
    assert.equal(today.overview.callCount, 2)
    assert.equal(today.overview.recordCount, 3)
    assert.equal(today.overview.dryRunExcludedCount, 2)
    assert.equal(today.trend.granularity, 'hour')
    assert.equal(today.trend.buckets.length, 15) // 00:00 .. 14:00
    assert.equal(today.trend.buckets[0].beforeTokens, 0) // zero-data slot retained
    assert.equal(today.sessions.total, 1)
    assert.equal(today.sessions.items[0].branch, 'feature/stats')
    assert.equal(today.sessions.items[0].project, 'Alpha Project')

    // Snippet search finds s-alpha without leaking before_text into response.
    const searched = await store.queryDashboard({ range: 'today', nowMs: now, search: 'unique-needle-xyz' })
    assert.equal(searched.sessions.total, 1)
    assert.equal(searched.sessions.items[0].beforeText, undefined)

    // 7d dashboard includes RTK minimal schema row from ws2.
    const week = await store.queryDashboard({ range: '7d', nowMs: now, sort: 'saved', limit: 1, offset: 0 })
    assert.equal(week.trend.granularity, 'day')
    assert.equal(week.trend.buckets.length, 7)
    assert.equal(week.sessions.total, 2)
    assert.equal(week.sessions.hasMore, true)
    assert.equal(week.sessions.items[0].sessionId, 's-alpha')
    assert.equal(week.overview.savedTokens, 1010)

    // Lazy session details & diff endpoints for chained record.
    const details = await store.querySessionDetails({ sessionId: 's-alpha', range: 'today', nowMs: now })
    assert.equal(details.total, 2)
    const chained = details.items.find((i) => i.stageCount === 2)
    assert.ok(chained)
    assert.equal(chained.beforeTokens, 1000)
    assert.equal(chained.afterTokens, 100)
    assert.equal(chained.beforeLines, 3)
    assert.equal(chained.afterLines, 1)
    assert.deepEqual(chained.appliedOperations, ['terminal_cleanup', 'build_log_reduction'])

    const diff = await store.queryRecordDiff({ dbId: chained.dbId, id: chained.id, lastId: chained.lastId })
    assert.equal(diff.id, s1)
    assert.equal(diff.lastId, s2)
    assert.equal(diff.beforeText, 'raw line 1\nraw line 2\nunique-needle-xyz\n')
    assert.equal(diff.afterText, 'final\n')
    assert.equal(diff.textTrimmed, false)

    // Markdown export & diff summary helpers.
    const md = buildMarkdownReport({ data: today, sessions: today.sessions.items, rangeLabel: 'Today', t: (k) => k })
    assert.match(md, /950/)
    assert.match(md, /Fix build failure/)
    const summary = buildDiffSummary(diff, (k) => k)
    assert.match(summary, /1,000 -> 100/)

    // Diagnostics is strictly read-only and never creates missing DBs.
    const diag = await store.queryDiagnostics()
    assert.equal(existsSync(join(missingWs, '.tokenless', 'stats.db')), false)
    assert.equal(diag.storage.otherAgentRecords, 1)
    assert.ok(diag.storage.stashBytes > 0)
    assert.equal(diag.overallStatus, 'ok')
  })

  it('chooses weekly vs monthly buckets for range=all and preserves zero slots', () => {
    const now = new Date(2026, 10, 15, 12, 0, 0).getTime()
    const weekly = buildTrendBuckets('all', now, now - 40 * 24 * 3600_000)
    assert.equal(weekly.granularity, 'week')
    assert.ok(weekly.buckets.length >= 6)

    const monthly = buildTrendBuckets('all', now, new Date(2026, 0, 5).getTime())
    assert.equal(monthly.granularity, 'month')
    assert.equal(monthly.buckets.length, 11) // Jan..Nov 2026
  })

  it('executes all 5 agent-scoped storage cleanup actions without touching other agents or stash.db', async () => {
    const now = new Date(2026, 5, 15, 12, 0, 0).getTime()
    const DAY = 24 * 3600_000
    const ws = makeTemp('tl-clean-')
    const fakeHome = makeTemp('tl-chome-')
    const dbPath = join(ws, '.tokenless', 'stats.db')
    const stashPath = join(ws, '.tokenless', 'stash.db')

    const db = initFullStatsDb(dbPath)
    insertRow(db, { ms: now - 5 * DAY, sessionId: 's1', beforeTokens: 100, afterTokens: 50, beforeText: 'recent', afterText: 'r' })
    insertRow(db, { ms: now - 45 * DAY, sessionId: 's1', beforeTokens: 100, afterTokens: 50, beforeText: 'mid', afterText: 'm' })
    insertRow(db, { ms: now - 120 * DAY, sessionId: 's1', beforeTokens: 100, afterTokens: 50, beforeText: 'old', afterText: 'o' })
    insertRow(db, { ms: now - 120 * DAY, agentId: 'codex', sessionId: 'sc', beforeTokens: 500, afterTokens: 50, beforeText: 'keep-me', afterText: 'k' })
    db.close()

    const stash = new DatabaseSync(stashPath)
    stash.exec('CREATE TABLE stash (hash TEXT PRIMARY KEY, payload BLOB);')
    stash.prepare('INSERT INTO stash VALUES (?, ?)').run('0'.repeat(24), Buffer.from('stay'))
    stash.close()

    const host = createMockCordis({ workspaces: [{ path: ws }] })
    const store = createStatsStore({
      ctx: host.ctx,
      env: { HOME: fakeHome },
      config: { cwd: ws, includeDefaultHome: false },
    })

    const scopeFrom = (preview) => ({
      cutoffAt: preview.cutoffAt,
      targets: preview.affectedDbs.map((d) => ({
        dbId: d.dbId,
        maxRowId: d.maxRowId,
        clearEpoch: d.clearEpoch,
        ...(d.maxRetrieveId !== undefined ? { maxRetrieveId: d.maxRetrieveId } : {}),
      })),
    })

    // Missing confirm, targets, clearEpoch, or cutoffAt (for timed actions) must fail.
    await assert.rejects(() => store.executeStorageCleanup({ action: 'trim-text-30d', nowMs: now }))
    await assert.rejects(
      () => store.executeStorageCleanup({ action: 'trim-text-30d', confirm: true }),
      (err) => err?.code === 'tokenless/bad-request',
    )
    await assert.rejects(
      () => store.executeStorageCleanup({ action: 'trim-text-30d', confirm: true, targets: [] }),
      (err) => err?.code === 'tokenless/bad-request',
    )
    await assert.rejects(
      () => store.executeStorageCleanup({ action: 'clear-all', confirm: true, targets: [{ dbId: 'd1', maxRowId: 1 }] }),
      (err) => err?.code === 'tokenless/bad-request',
    )

    // 1. trim-text-30d
    const p1 = await store.previewStorageCleanup({ action: 'trim-text-30d', nowMs: now })
    assert.equal(p1.affectedRows, 2)
    assert.equal(p1.otherAgentRows, 1)
    const r1 = await store.executeStorageCleanup({ action: 'trim-text-30d', confirm: true, ...scopeFrom(p1) })
    assert.equal(r1.updatedRows, 2)

    // 2. trim-text-all
    const p2 = await store.previewStorageCleanup({ action: 'trim-text-all', nowMs: now })
    const r2 = await store.executeStorageCleanup({ action: 'trim-text-all', confirm: true, ...scopeFrom(p2) })
    assert.equal(r2.updatedRows, 1)

    // Numeric stats still intact after trim.
    const afterTrim = await store.queryDashboard({ range: 'all', nowMs: now })
    assert.equal(afterTrim.overview.callCount, 3)

    // 3. delete-90d
    const p3 = await store.previewStorageCleanup({ action: 'delete-90d', nowMs: now })
    const r3 = await store.executeStorageCleanup({ action: 'delete-90d', confirm: true, ...scopeFrom(p3) })
    assert.equal(r3.deletedRows, 1)

    // 4. delete-30d
    const p4 = await store.previewStorageCleanup({ action: 'delete-30d', nowMs: now })
    const r4 = await store.executeStorageCleanup({ action: 'delete-30d', confirm: true, ...scopeFrom(p4) })
    assert.equal(r4.deletedRows, 1)

    // 5. clear-all
    const p5 = await store.previewStorageCleanup({ action: 'clear-all', nowMs: now })
    const r5 = await store.executeStorageCleanup({ action: 'clear-all', confirm: true, ...scopeFrom(p5) })
    assert.equal(r5.deletedRows, 1)

    // Shared DB file, other-agent row (with its text!), and stash.db survive intact.
    assert.equal(existsSync(dbPath), true)
    const verifyDb = new DatabaseSync(dbPath, { readOnly: true })
    const remaining = verifyDb.prepare('SELECT agent_id, before_text FROM stats').all()
    verifyDb.close()
    assert.deepEqual(remaining.map((r) => ({ agent_id: r.agent_id, before_text: r.before_text })), [
      { agent_id: 'codex', before_text: 'keep-me' },
    ])
    const verifyStash = new DatabaseSync(stashPath, { readOnly: true })
    assert.equal(verifyStash.prepare('SELECT COUNT(*) AS c FROM stash').get().c, 1)
    verifyStash.close()
  })

  it('restricts cleanup execution strictly to the previewed databases, row IDs, and cutoff', async () => {
    const now = new Date(2026, 5, 15, 12, 0, 0).getTime()
    const DAY = 24 * 3600_000
    const wsA = makeTemp('tl-clean-a-')
    const wsB = makeTemp('tl-clean-b-')
    const fakeHome = makeTemp('tl-chome-')
    const dbAPath = join(wsA, '.tokenless', 'stats.db')
    const dbBPath = join(wsB, '.tokenless', 'stats.db')

    const dbA = initFullStatsDb(dbAPath)
    const deletedRowId = insertRow(dbA, { ms: now - 31 * DAY, sessionId: 'sa', beforeTokens: 100, afterTokens: 50 })
    const keptRowId = insertRow(dbA, { ms: now - 29 * DAY, sessionId: 'sa', beforeTokens: 100, afterTokens: 50 })
    dbA.prepare(
      'INSERT INTO compression_artifacts (stats_id, hash, compressor_id, emitted) VALUES (?, ?, ?, ?)',
    ).run(deletedRowId, 'c'.repeat(24), 'diff', 1)
    // Pre-existing orphan artifact unrelated to the deleted DSH row must stay untouched.
    dbA.prepare(
      'INSERT INTO compression_artifacts (stats_id, hash, compressor_id, emitted) VALUES (?, ?, ?, ?)',
    ).run(99999, 'd'.repeat(24), 'diff', 1)
    dbA.prepare(
      'INSERT INTO retrieve_events (timestamp, timestamp_ns, hash, outcome, source, agent_id) VALUES (?, ?, ?, ?, ?, ?)',
    ).run(new Date(now - 31 * DAY).toISOString(), BigInt(now - 31 * DAY) * 1_000_000n, 'a'.repeat(24), 'ok', 'tool', 'dsh')
    dbA.close()

    const workspaces = [{ path: wsA }]
    const host = createMockCordis({ workspaces })
    const store = createStatsStore({
      ctx: host.ctx,
      env: { HOME: fakeHome },
      config: { cwd: wsA, includeDefaultHome: false },
    })

    const preview = await store.previewStorageCleanup({ action: 'delete-30d', nowMs: now })
    assert.equal(preview.affectedRows, 1)
    assert.equal(preview.affectedDbs.length, 1)

    // Mutate after preview: insert a new row and retrieve_event into wsA (even
    // with an older timestamp) and register a new workspace wsB.
    const dbA2 = new DatabaseSync(dbAPath)
    const lateRowId = insertRow(dbA2, { ms: now - 40 * DAY, sessionId: 'sa', beforeTokens: 100, afterTokens: 50 })
    dbA2.prepare(
      'INSERT INTO retrieve_events (timestamp, timestamp_ns, hash, outcome, source, agent_id) VALUES (?, ?, ?, ?, ?, ?)',
    ).run(new Date(now - 40 * DAY).toISOString(), BigInt(now - 40 * DAY) * 1_000_000n, 'b'.repeat(24), 'ok', 'tool', 'dsh')
    dbA2.close()
    const dbB = initFullStatsDb(dbBPath)
    insertRow(dbB, { ms: now - 40 * DAY, sessionId: 'sb', beforeTokens: 100, afterTokens: 50 })
    dbB.close()
    workspaces.push({ path: wsB })

    const res = await store.executeStorageCleanup({
      action: 'delete-30d',
      confirm: true,
      cutoffAt: preview.cutoffAt,
      targets: preview.affectedDbs.map((d) => ({
        dbId: d.dbId,
        maxRowId: d.maxRowId,
        clearEpoch: d.clearEpoch,
        ...(d.maxRetrieveId !== undefined ? { maxRetrieveId: d.maxRetrieveId } : {}),
      })),
    })
    assert.equal(res.deletedRows, 1)
    assert.equal(res.deletedArtifacts, 1)
    assert.equal(res.deletedRetrieveEvents, 1)

    const checkA = new DatabaseSync(dbAPath, { readOnly: true })
    assert.deepEqual(checkA.prepare('SELECT id FROM stats ORDER BY id').all().map((r) => Number(r.id)), [keptRowId, lateRowId])
    assert.deepEqual(checkA.prepare('SELECT hash FROM compression_artifacts').all().map((r) => r.hash), ['d'.repeat(24)])
    assert.deepEqual(checkA.prepare('SELECT hash FROM retrieve_events').all().map((r) => r.hash), ['b'.repeat(24)])
    checkA.close()

    const checkB = new DatabaseSync(dbBPath, { readOnly: true })
    assert.equal(checkB.prepare('SELECT COUNT(*) AS c FROM stats').get().c, 1)
    checkB.close()
  })

  it('retains newest rows and pushes date range before applying row limits', async () => {
    const now = new Date(2026, 5, 15, 12, 0, 0).getTime()
    const DAY = 24 * 3600_000
    const ws = makeTemp('tl-limit-')
    const fakeHome = makeTemp('tl-lhome-')
    const dbPath = join(ws, '.tokenless', 'stats.db')

    const db = initFullStatsDb(dbPath)
    for (let i = 1; i <= 4; i += 1) {
      insertRow(db, {
        ms: now - (10 - i) * DAY,
        sessionId: 's-big',
        beforeTokens: 20 + i * 10,
        afterTokens: 10,
      })
    }
    const todayId = insertRow(db, {
      ms: now - 60_000,
      sessionId: 's-big',
      beforeTokens: 150,
      afterTokens: 50,
    })
    db.close()

    const host = createMockCordis({ workspaces: [{ path: ws }] })
    const store = createStatsStore({
      ctx: host.ctx,
      env: { HOME: fakeHome },
      config: { cwd: ws, includeDefaultHome: false },
      maxRowsPerDb: 3,
      maxSessionDetailRows: 2,
    })

    const today = await store.queryDashboard({ range: 'today', nowMs: now })
    assert.equal(today.overview.savedTokens, 100)
    assert.equal(today.overview.callCount, 1)
    assert.equal(today.scope.truncated, false)

    const emptyLater = await store.queryDashboard({ range: 'today', nowMs: now + 2 * DAY })
    assert.equal(emptyLater.overview.savedTokens, 0)
    assert.equal(emptyLater.hasHistoricalRecords, true)

    const all = await store.queryDashboard({ range: 'all', nowMs: now })
    assert.equal(all.overview.callCount, 3)
    assert.equal(all.overview.savedTokens, 190)
    assert.equal(all.scope.truncated, true)

    const details = await store.querySessionDetails({ sessionId: 's-big', range: 'all', nowMs: now })
    assert.equal(details.truncated, true)
    assert.equal(details.items.length, 2)
    assert.deepEqual(details.items.map((item) => item.id), [todayId, todayId - 1])
  })

  it('skips cleanup when stats_maintenance.clear_epoch changes after preview', async () => {
    const now = new Date(2026, 5, 15, 12, 0, 0).getTime()
    const ws = makeTemp('tl-epoch-')
    const fakeHome = makeTemp('tl-ehome-')
    const dbPath = join(ws, '.tokenless', 'stats.db')

    const db = initFullStatsDb(dbPath)
    db.exec(`
      CREATE TABLE stats_maintenance (
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        last_retention_row_id INTEGER NOT NULL DEFAULT 0,
        clear_epoch INTEGER NOT NULL DEFAULT 0
      );
    `)
    const firstId = insertRow(db, { ms: now - 10_000, sessionId: 'old', beforeTokens: 100, afterTokens: 40 })
    db.prepare('INSERT INTO compression_artifacts (stats_id, hash, compressor_id, emitted) VALUES (?, ?, ?, ?)').run(firstId, '1'.repeat(24), 'diff', 1)
    db.close()

    const host = createMockCordis({ workspaces: [{ path: ws }] })
    const store = createStatsStore({
      ctx: host.ctx,
      env: { HOME: fakeHome },
      config: { cwd: ws, includeDefaultHome: false },
    })

    const preview = await store.previewStorageCleanup({ action: 'clear-all', nowMs: now })
    assert.equal(preview.affectedDbs[0].clearEpoch, 0)
    assert.equal(preview.affectedDbs[0].maxRowId, 1)

    // Simulate `tokenless stats clear --yes` followed by a fresh record reusing id = 1.
    const db2 = new DatabaseSync(dbPath)
    db2.exec(`
      DELETE FROM stats;
      DELETE FROM compression_artifacts;
      DELETE FROM retrieve_events;
      DELETE FROM sqlite_sequence WHERE name IN ('stats', 'retrieve_events');
      INSERT INTO stats_maintenance (singleton, last_retention_row_id, clear_epoch)
      VALUES (1, 0, 1)
      ON CONFLICT(singleton) DO UPDATE SET last_retention_row_id = 0, clear_epoch = clear_epoch + 1;
    `)
    const newId = insertRow(db2, { ms: now - 1_000, sessionId: 'new-sess', beforeTokens: 200, afterTokens: 50 })
    assert.equal(newId, 1)
    db2.prepare('INSERT INTO compression_artifacts (stats_id, hash, compressor_id, emitted) VALUES (?, ?, ?, ?)').run(newId, '2'.repeat(24), 'diff', 1)
    db2.close()

    const res = await store.executeStorageCleanup({
      action: 'clear-all',
      confirm: true,
      targets: preview.affectedDbs.map((d) => ({
        dbId: d.dbId,
        maxRowId: d.maxRowId,
        clearEpoch: d.clearEpoch,
      })),
    })
    assert.equal(res.deletedRows, 0)
    assert.equal(res.deletedArtifacts, 0)
    assert.equal(res.skippedDbs.length, 1)
    assert.match(res.skippedDbs[0].reason, /reset after preview/)

    const verify = new DatabaseSync(dbPath, { readOnly: true })
    assert.equal(verify.prepare('SELECT session_id FROM stats WHERE id = 1').get().session_id, 'new-sess')
    assert.equal(verify.prepare('SELECT hash FROM compression_artifacts WHERE stats_id = 1').get().hash, '2'.repeat(24))
    verify.close()
  })

  it('keeps linked chains spanning a time-bucket boundary intact in session details', async () => {
    const t1 = new Date(2026, 5, 15, 7, 59, 59).getTime()
    const t2 = new Date(2026, 5, 15, 8, 0, 0).getTime()
    const now = new Date(2026, 5, 15, 9, 30, 0).getTime()
    const ws = makeTemp('tl-bucket-')
    const fakeHome = makeTemp('tl-bhome-')
    const dbPath = join(ws, '.tokenless', 'stats.db')

    const db = initFullStatsDb(dbPath)
    insertRow(db, {
      ms: t1,
      sessionId: 's-cross',
      toolUseId: 'tu-1',
      beforeTokens: 1000,
      afterTokens: 400,
      beforeText: 'raw-output',
      afterText: 'mid-output',
    })
    const id2 = insertRow(db, {
      ms: t2,
      sessionId: 's-cross',
      toolUseId: 'tu-1',
      beforeTokens: 400,
      afterTokens: 100,
      beforeText: 'mid-output',
      afterText: 'final-output',
    })
    db.close()

    const host = createMockCordis({ workspaces: [{ path: ws }] })
    const store = createStatsStore({
      ctx: host.ctx,
      env: { HOME: fakeHome },
      config: { cwd: ws, includeDefaultHome: false },
    })

    const dash = await store.queryDashboard({ range: 'today', nowMs: now })
    assert.equal(dash.overview.savedTokens, 900)
    const bucket07 = dash.trend.buckets.find((b) => b.label === '07:00')
    assert.equal(bucket07.savedTokens, 900)

    const details = await store.querySessionDetails({
      sessionId: 's-cross',
      range: 'today',
      bucketKey: bucket07.key,
      nowMs: now,
    })
    assert.equal(details.savedTokens, 900)
    assert.equal(details.items.length, 1)
    assert.equal(details.items[0].lastId, id2)
  })

  it('persists workspace entries per file without creating on read or losing concurrent flushes', async () => {
    const base = makeTemp('tl-reg-')
    const regDir = join(base, 'workspaces')
    const r1 = createWorkspaceRegistry(regDir)
    assert.deepEqual(r1.listDataDirs(), [])
    assert.equal(r1.listSessions().size, 0)
    assert.equal(existsSync(regDir), false)

    const r2 = createWorkspaceRegistry(regDir)
    r2.record({ dataDir: '/tmp/ws-b/.tokenless', sessionId: 'sb', cwd: '/tmp/ws-b' })
    r2.flush()
    writeFileSync(join(regDir, 'd-corrupt.json'), '{not-json')

    // Long-running reader picks up entries flushed by another process and preserves them on its own flush.
    assert.deepEqual(r1.listDataDirs().map((e) => e.dataDir), ['/tmp/ws-b/.tokenless'])
    r1.record({ dataDir: '/tmp/ws-a/.tokenless', sessionId: 'sa', cwd: '/tmp/ws-a' })
    r1.flush()
    assert.deepEqual(r1.listDataDirs().map((e) => e.dataDir).sort(), ['/tmp/ws-a/.tokenless', '/tmp/ws-b/.tokenless'])

    // Real two-process concurrent flush across 5 synchronized barrier rounds.
    const pathsUrl = new URL('../src/host/paths.js', import.meta.url).href
    const workerScript = `
      import { existsSync, writeFileSync } from 'node:fs';
      const [pathsUrl, dir, readyFile, goFile, dataDir, sessionId, cwd] = process.argv.slice(1);
      const { createWorkspaceRegistry } = await import(pathsUrl);
      const reg = createWorkspaceRegistry(dir);
      reg.record({ dataDir, sessionId, cwd });
      writeFileSync(readyFile, '1');
      const gate = new Int32Array(new SharedArrayBuffer(4));
      const deadline = Date.now() + 10000;
      while (!existsSync(goFile)) {
        if (Date.now() > deadline) throw new Error('Timed out waiting for flush barrier');
        Atomics.wait(gate, 0, 0, 1);
      }
      reg.flush();
    `
    const runWorker = (args) => new Promise((resolveDone, rejectDone) => {
      const child = spawn(process.execPath, ['--input-type=module', '-e', workerScript, ...args], { stdio: 'pipe' })
      let stderr = ''
      child.stderr.on('data', (chunk) => { stderr += chunk })
      child.on('error', rejectDone)
      child.on('exit', (code) => (code === 0 ? resolveDone() : rejectDone(new Error(`worker exit ${code}: ${stderr}`))))
    })
    for (let round = 0; round < 5; round += 1) {
      const roundDir = join(base, `round-${round}`)
      const targetDir = join(roundDir, 'workspaces')
      mkdirSync(roundDir, { recursive: true })
      const readyA = join(roundDir, 'ready-a')
      const readyB = join(roundDir, 'ready-b')
      const goFile = join(roundDir, 'go')
      const pA = runWorker([pathsUrl, targetDir, readyA, goFile, `/tmp/ws-${round}-a/.tokenless`, `s-${round}-a`, `/tmp/ws-${round}-a`])
      const pB = runWorker([pathsUrl, targetDir, readyB, goFile, `/tmp/ws-${round}-b/.tokenless`, `s-${round}-b`, `/tmp/ws-${round}-b`])
      const deadline = Date.now() + 10_000
      while (!existsSync(readyA) || !existsSync(readyB)) {
        assert.ok(Date.now() <= deadline, `round ${round}: workers did not reach barrier`)
        await new Promise((r) => setTimeout(r, 5))
      }
      writeFileSync(goFile, '1')
      await Promise.all([pA, pB])

      const files = readdirSync(targetDir)
      assert.equal(files.some((f) => f.includes('.tmp.')), false, `round ${round}: stray temp file in ${files}`)
      const reader = createWorkspaceRegistry(targetDir)
      assert.deepEqual(
        reader.listDataDirs().map((e) => [e.dataDir, e.cwd]).sort((a, b) => a[0].localeCompare(b[0])),
        [
          [`/tmp/ws-${round}-a/.tokenless`, `/tmp/ws-${round}-a`],
          [`/tmp/ws-${round}-b/.tokenless`, `/tmp/ws-${round}-b`],
        ],
      )
      const sessionMap = reader.listSessions()
      assert.equal(sessionMap.get(`s-${round}-a`)?.cwd, `/tmp/ws-${round}-a`)
      assert.equal(sessionMap.get(`s-${round}-b`)?.cwd, `/tmp/ws-${round}-b`)
    }
  })
})
