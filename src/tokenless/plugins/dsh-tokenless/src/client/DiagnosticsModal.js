/**
 * Read-only diagnostics modal displaying live plugin, bundled CLI, hook,
 * recovery, configuration, and SQLite database checks.
 */
import { formatBytes, formatDateTime, formatInt, formatShortDate, isReactComponent, tr } from './format.js'

const CHECK_LABEL_KEYS = {
  binary: 'checkBinary',
  lifecycle: 'checkLifecycle',
  compression: 'checkCompression',
  stats: 'checkStats',
  recovery: 'checkRecovery',
  databases: 'checkDatabases',
}

const OVERALL_STATUS = {
  ok: { dot: 'ok', key: 'statusRunning' },
  preparing: { dot: 'info', key: 'statusPreparing' },
  warn: { dot: 'warn', key: 'statusWarn' },
  error: { dot: 'error', key: 'statusError' },
}

export function createDiagnosticsModal(React, primitives) {
  const h = React.createElement
  const { Modal, Button } = primitives

  function renderBtn({ variant = 'outline', className = '', ...rest }, label) {
    if (isReactComponent(Button)) return h(Button, { size: 'sm', variant, className: className || undefined, ...rest }, label)
    return h('button', { type: 'button', className: `tl-btn tl-btn--${variant} ${className}`.trim(), ...rest }, label)
  }

  return function DiagnosticsModal({ open, loading, error, data, onClose, onRecheck, onRetryInit, t }) {
    if (!open) return null

    const bin = data?.binary
    const cfg = data?.configState
    const st = data?.storage
    const canRetry = bin && (bin.status === 'failed' || bin.status === 'idle')

    const overall = data ? (OVERALL_STATUS[data.overallStatus] || { dot: 'info', key: 'statusWarn' }) : null
    const versionsText = data ? tr(t, 'diagVersionsValue', {
      plugin: `v${data.pluginVersion}`,
      cli: bin?.cliVersion ? `v${bin.cliVersion}` : tr(t, 'diagNotDetected'),
    }) : ''

    const facts = data ? [
      [tr(t, 'diagPlatform'), `${data.platform} / ${data.arch}`],
      [tr(t, 'diagBinaryState'), bin ? `${bin.status}${bin.reused ? ' (cached)' : ''} · ${bin.source}` : '-'],
      [tr(t, 'diagBinaryPath'), bin?.binaryPath || tr(t, 'diagNotDetected')],
      [tr(t, 'diagLifecycle'), data.lifecycle?.hooksRegistered ? `connected (${data.lifecycle.rpcTransport})` : 'disconnected'],
      [tr(t, 'diagCompression'), cfg?.responseCompressionEnabled ? (cfg.dryRun ? 'dry-run' : 'enabled') : 'disabled'],
      [tr(t, 'diagStats'), cfg?.statsEnabled ? 'enabled' : 'disabled'],
      [tr(t, 'diagRecovery'), data.recovery?.available ? `${data.recovery.activeMethod?.kind}${data.recovery.toolName && data.recovery.activeMethod?.kind === 'tool' ? ` (${data.recovery.toolName})` : ''}` : 'unavailable'],
      [tr(t, 'diagLastCompression'), data.lifecycle?.lastCompressionAt ? formatDateTime(data.lifecycle.lastCompressionAt) : tr(t, 'diagNever')],
      [tr(t, 'diagTotalStorage'), formatBytes(st?.totalBytes || 0)],
      [tr(t, 'diagRecordSummary'), [
        tr(t, 'diagRecordsDetail', { agent: formatInt(st?.agentRecords || 0), other: formatInt(st?.otherAgentRecords || 0) }),
        st?.earliestAt && st?.latestAt ? tr(t, 'diagSpan', { from: formatShortDate(st.earliestAt), to: formatShortDate(st.latestAt) }) : '',
      ].filter(Boolean).join(' · ')],
    ] : []

    const body = h('div', { className: 'tl-diag-body' },
      loading && !data ? h('div', { className: 'tl-detail-state' }, tr(t, 'diagChecking')) : null,
      error ? h('div', { className: 'tl-detail-state tl-detail-state--error' }, error) : null,
      data ? h(React.Fragment, null,
        h('div', { className: 'tl-diag-summary' },
          h('div', { className: 'tl-diag-summary-line' },
            h('span', { className: 'tl-diag-label' }, tr(t, 'diagOverall')),
            h('span', { className: 'tl-diag-status' },
              h('span', { className: `tl-status-dot tl-status-dot--${overall.dot}` }),
              tr(t, overall.key),
            ),
          ),
          h('div', { className: 'tl-diag-summary-line' },
            h('span', { className: 'tl-diag-label' }, tr(t, 'diagVersions')),
            h('span', { className: 'tl-diag-versions tl-mono' }, versionsText),
          ),
        ),

        h('h4', { className: 'tl-diag-heading' }, tr(t, 'diagDetails')),
        h('div', { className: 'tl-diag-list' },
          facts.map(([label, value]) => h('div', { key: label, className: 'tl-diag-row' },
            h('span', { className: 'tl-diag-label' }, label),
            h('span', { className: 'tl-diag-value tl-mono' }, String(value ?? '')),
          )),
        ),

        h('h4', { className: 'tl-diag-heading' }, tr(t, 'diagChecks')),
        h('div', { className: 'tl-check-list' },
          (data.checks || []).map((check) => h('div', { key: check.id, className: `tl-check-item tl-check-item--${check.status}` },
            h('div', { className: 'tl-check-head' },
              h('span', { className: `tl-status-dot tl-status-dot--${check.status}` }),
              h('strong', null, tr(t, CHECK_LABEL_KEYS[check.id] || check.id)),
              h('span', { className: 'tl-check-val tl-mono' }, check.value),
            ),
            check.detail ? h('div', { className: 'tl-check-detail' }, check.detail) : null,
            check.hint ? h('div', { className: 'tl-check-hint' }, check.hint) : null,
          )),
        ),

        data.lifecycle?.lastError ? h('div', { className: 'tl-check-item tl-check-item--warn' },
          h('div', { className: 'tl-check-head' },
            h('span', { className: 'tl-status-dot tl-status-dot--warn' }),
            h('strong', null, `Last runtime error (${data.lifecycle.lastError.operation})`),
            h('span', { className: 'tl-check-val' }, formatDateTime(data.lifecycle.lastError.at)),
          ),
          h('div', { className: 'tl-check-detail tl-mono' }, data.lifecycle.lastError.message),
        ) : null,

        h('h4', { className: 'tl-diag-heading' }, tr(t, 'diagDatabases')),
        h('div', { className: 'tl-db-list' },
          (st?.databases || []).map((db) => h('div', { key: db.dbId, className: 'tl-db-card' },
            h('div', { className: 'tl-db-line' },
              h('span', { className: 'tl-db-tag' }, tr(t, 'diagStatsDb')),
              h('span', { className: `tl-db-status tl-db-status--${db.statsStatus}` }, db.statsStatus),
              h('span', { className: 'tl-db-size' }, formatBytes(db.statsBytes)),
              h('span', { className: 'tl-db-size' }, `${formatInt(db.agentRecords)} rows`),
              h('span', { className: 'tl-db-src' }, (db.sources || []).join(', ')),
            ),
            h('div', { className: 'tl-db-path tl-mono' }, db.statsPath),
            db.statsError ? h('div', { className: 'tl-check-hint' }, db.statsError) : null,
            h('div', { className: 'tl-db-line tl-db-line--stash' },
              h('span', { className: 'tl-db-tag' }, tr(t, 'diagStashDb')),
              h('span', { className: `tl-db-status tl-db-status--${db.stashStatus}` }, db.stashStatus),
              h('span', { className: 'tl-db-size' }, formatBytes(db.stashBytes)),
              db.stashExists ? h('span', { className: 'tl-db-size' }, `${formatInt(db.stashEntries)} entries`) : null,
            ),
            h('div', { className: 'tl-db-path tl-mono' }, db.stashPath),
          )),
        ),
      ) : null,
    )

    const footer = h('div', { className: 'tl-modal-footer' },
      canRetry ? renderBtn({ variant: 'outline', onClick: onRetryInit, disabled: loading }, tr(t, 'diagRetryInit')) : null,
      renderBtn({ variant: 'outline', onClick: onRecheck, disabled: loading }, tr(t, loading ? 'diagChecking' : 'diagRecheck')),
      renderBtn({ variant: 'primary', onClick: onClose }, tr(t, 'close')),
    )

    if (isReactComponent(Modal)) {
      return h(Modal, {
        open,
        onClose,
        title: tr(t, 'diagTitle'),
        closeLabel: tr(t, 'close'),
        className: 'tl-modal-wide',
        contentClassName: 'tl-modal-content',
        footer,
      }, body)
    }
    return h('div', { className: 'tl-drawer-root' },
      h('div', { className: 'tl-drawer-mask', onClick: onClose }),
      h('div', { className: 'tl-fallback-modal tl-modal-wide', role: 'dialog', 'aria-modal': 'true', 'aria-label': tr(t, 'diagTitle') },
        h('div', { className: 'tl-drawer-head' }, h('h3', { className: 'tl-drawer-title' }, tr(t, 'diagTitle'))),
        body,
        footer,
      ),
    )
  }
}
