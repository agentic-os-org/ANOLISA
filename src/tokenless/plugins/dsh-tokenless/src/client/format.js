/** Formatting helpers, Markdown report builder, and comparison summary builder. */

/** Return true for function, class, or React exotic components (for example, `forwardRef`). */
export function isReactComponent(value) {
  return typeof value === 'function' || (typeof value === 'object' && value !== null && Boolean(value.$$typeof))
}

/** Interpolate `{key}` placeholders safely without failing on missing DSH params. */
export function tr(t, key, params) {
  let text = typeof t === 'function' ? t(key, params) : key
  if (typeof text !== 'string') text = String(key)
  if (params && typeof params === 'object') {
    for (const [k, v] of Object.entries(params)) {
      text = text.replaceAll(`{${k}}`, String(v ?? ''))
    }
  }
  return text
}

export function formatInt(value) {
  const n = Math.round(Number(value) || 0)
  return n.toLocaleString('en-US')
}

export function formatCompact(value) {
  const n = Number(value) || 0
  const abs = Math.abs(n)
  if (abs >= 1_000_000) return `${(n / 1_000_000).toFixed(abs >= 10_000_000 ? 0 : 1).replace(/\.0$/, '')}M`
  if (abs >= 1_000) return `${(n / 1_000).toFixed(abs >= 100_000 ? 0 : 1).replace(/\.0$/, '')}K`
  return String(Math.round(n))
}

export function formatBytes(value) {
  const n = Math.max(0, Number(value) || 0)
  if (n >= 1024 * 1024 * 1024) return `${(n / (1024 * 1024 * 1024)).toFixed(2).replace(/\.?0+$/, '')} GB`
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1).replace(/\.0$/, '')} MB`
  if (n >= 1024) return `${(n / 1024).toFixed(n >= 10 * 1024 ? 0 : 1).replace(/\.0$/, '')} KB`
  return `${Math.round(n)} B`
}

export function formatPercent(rate, decimals = 0) {
  const pct = Math.max(0, Math.min(100, (Number(rate) || 0) * 100))
  return `${pct.toFixed(decimals)}%`
}

export function formatContexts(value) {
  const n = Math.max(0, Number(value) || 0)
  if (n === 0) return '0'
  if (n < 0.01) return '<0.01'
  if (n < 10) return n.toFixed(2).replace(/0+$/, '').replace(/\.$/, '')
  return n.toFixed(1).replace(/\.0$/, '')
}

function pad2(n) {
  return String(n).padStart(2, '0')
}

export function formatClock(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return '--:--'
  const d = new Date(ms)
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`
}

export function formatDateTime(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return ''
  const d = new Date(ms)
  const now = new Date()
  const sameDay = d.getFullYear() === now.getFullYear()
    && d.getMonth() === now.getMonth()
    && d.getDate() === now.getDate()
  if (sameDay) return formatClock(ms)
  if (d.getFullYear() === now.getFullYear()) {
    return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${formatClock(ms)}`
  }
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${formatClock(ms)}`
}

export function formatShortDate(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return ''
  const d = new Date(ms)
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`
}

export function operationLabel(t, operation) {
  switch (operation) {
    case 'rewrite-command': return tr(t, 'opRewriteCommand')
    case 'compress-schema': return tr(t, 'opCompressSchema')
    case 'compress-toon': return tr(t, 'opCompressToon')
    default: return tr(t, 'opCompressResponse')
  }
}

export function shortSessionId(sessionId) {
  if (!sessionId) return ''
  return sessionId.length > 14 ? `${sessionId.slice(0, 8)}…${sessionId.slice(-4)}` : sessionId
}

/** Build a Markdown report for the current overview and loaded sessions. */
export function buildMarkdownReport({ data, sessions, rangeLabel, t }) {
  const ov = data.overview
  const lines = [
    `# Tokenless Report (${rangeLabel})`,
    '',
    `- Generated: ${new Date(data.syncedAt || Date.now()).toISOString()}`,
    `- Scope: \`agent_id=${data.scope?.agentId || 'dsh'}\` (${data.scope?.existingCount ?? 0} DB)`,
    `- Saved tokens: **${formatInt(ov.savedTokens)}** (${formatPercent(ov.savingsRate, 1)})`,
    `- Before → After: ${formatInt(ov.beforeTokens)} → ${formatInt(ov.afterTokens)} tokens`,
    `- Reduced bytes: ${formatBytes(ov.savedBytes)} (${formatBytes(ov.beforeBytes)} → ${formatBytes(ov.afterBytes)})`,
    `- Optimized calls: ${formatInt(ov.callCount)} (${formatInt(ov.recordCount)} records, ${formatInt(ov.dedupToolCalls)} deduplicated tool calls)`,
    `- Equivalent 128K contexts: ${formatContexts(ov.equivalent128k)}`,
    '',
    '## Sessions',
    '',
    '| Session | Project | Branch | Optimizations | Before | After | Saved | Rate | Last active |',
    '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |',
  ]
  for (const s of sessions) {
    const label = escapeMd(s.displayTitle || s.title || (s.unscoped ? tr(t, 'unscopedSession') : s.sessionId))
    lines.push(
      `| ${label} | ${escapeMd(s.project || '-')} | ${escapeMd(s.branch || '-')} | ${s.callCount} | ${formatInt(s.beforeTokens)} | ${formatInt(s.afterTokens)} | ${formatInt(s.savedTokens)} | ${formatPercent(s.savingsRate, 1)} | ${formatDateTime(s.lastActiveAt)} |`,
    )
  }
  lines.push('', `> ${tr(t, 'disclaimer')}`, '')
  return lines.join('\n')
}

function escapeMd(text) {
  return String(text ?? '').replaceAll('|', '\\|').replace(/\r?\n/g, ' ')
}

/** Build a compact plain-text summary for one diff record. */
export function buildDiffSummary(diff, t) {
  return [
    `${operationLabel(t, diff.operation)} #${diff.id} (${diff.strategy || diff.operation})`,
    diff.summary ? `Summary: ${diff.summary}` : undefined,
    `Tokens: ${formatInt(diff.beforeTokens)} -> ${formatInt(diff.afterTokens)} (saved ${formatInt(diff.savedTokens)}, -${formatPercent(diff.savingsRate, 1)})`,
    `Size: ${formatBytes(diff.beforeBytes)} -> ${formatBytes(diff.afterBytes)}`,
    `Lines: ${diff.beforeLines} -> ${diff.afterLines}`,
    `Session: ${diff.sessionId}`,
  ].filter(Boolean).join('\n')
}

export async function copyText(text, writeClipboard) {
  if (typeof writeClipboard === 'function') {
    try {
      const ok = await writeClipboard(text)
      if (ok) return true
    } catch {
      // Fall through to navigator clipboard.
    }
  }
  if (typeof navigator !== 'undefined' && typeof navigator.clipboard?.writeText === 'function') {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      return false
    }
  }
  return false
}
