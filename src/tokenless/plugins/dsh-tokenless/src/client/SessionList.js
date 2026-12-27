/**
 * Session details list with sorting, search, bucket filter chip, pagination,
 * lazy inline call expansion, host session navigation, and distinct empty/init
 * onboarding states.
 */
import {
  formatBytes,
  formatClock,
  formatCompact,
  formatDateTime,
  formatInt,
  formatPercent,
  isReactComponent,
  operationLabel,
  shortSessionId,
  tr,
} from './format.js'

export function createSessionList(React, icons, primitives) {
  const h = React.createElement
  const { Button } = primitives

  function ActionButton({ variant = 'outline', size = 'sm', onClick, children, disabled }) {
    if (isReactComponent(Button)) {
      return h(Button, { variant, size, onClick, disabled }, children)
    }
    return h('button', { type: 'button', className: `tl-btn tl-btn--${variant}`, onClick, disabled }, children)
  }

  function renderEmptyState({
    data,
    hasActiveFilter,
    onClearFilter,
    onSwitchRange,
    onOpenDiagnostics,
    onRetryInit,
    onRefresh,
    t,
  }) {
    const binStatus = data?.binaryStatus?.status
    const cfg = data?.configState
    const dbErrors = data?.scope?.errors || []

    if (binStatus === 'preparing') {
      return h('div', { className: 'tl-empty' },
        h('div', { className: 'tl-empty-title' }, tr(t, 'statePreparingTitle')),
        h('p', { className: 'tl-empty-desc' }, tr(t, 'statePreparingDesc')),
        h('div', { className: 'tl-empty-actions' },
          h(ActionButton, { onClick: onOpenDiagnostics }, tr(t, 'viewDiagnostics')),
          h(ActionButton, { variant: 'primary', onClick: onRefresh }, tr(t, 'refreshData')),
        ),
      )
    }

    if (binStatus === 'failed' || binStatus === 'unsupported') {
      return h('div', { className: 'tl-empty tl-empty--error' },
        h('div', { className: 'tl-empty-title' }, tr(t, binStatus === 'unsupported' ? 'stateUnsupportedTitle' : 'stateFailedTitle')),
        data?.binaryStatus?.error ? h('p', { className: 'tl-empty-desc tl-mono' }, data.binaryStatus.error) : null,
        h('div', { className: 'tl-empty-actions' },
          binStatus === 'failed'
            ? h(ActionButton, { variant: 'primary', onClick: onRetryInit }, tr(t, 'diagRetryInit'))
            : null,
          h(ActionButton, { onClick: onOpenDiagnostics }, tr(t, 'viewDiagnostics')),
        ),
      )
    }

    if (dbErrors.length > 0 && !data?.hasHistoricalRecords) {
      return h('div', { className: 'tl-empty tl-empty--error' },
        h('div', { className: 'tl-empty-title' }, tr(t, 'stateDbErrorTitle')),
        h('p', { className: 'tl-empty-desc tl-mono' }, `${dbErrors[0].path}: ${dbErrors[0].message}`),
        h('div', { className: 'tl-empty-actions' },
          h(ActionButton, { onClick: onOpenDiagnostics }, tr(t, 'viewDiagnostics')),
          h(ActionButton, { variant: 'primary', onClick: onRefresh }, tr(t, 'refreshData')),
        ),
      )
    }

    if (hasActiveFilter) {
      return h('div', { className: 'tl-empty' },
        h('div', { className: 'tl-empty-title' }, tr(t, 'stateNoMatchTitle')),
        h('p', { className: 'tl-empty-desc' }, tr(t, 'stateNoMatchDesc')),
        h('div', { className: 'tl-empty-actions' },
          h(ActionButton, { variant: 'primary', onClick: onClearFilter }, tr(t, 'clearFilter')),
        ),
      )
    }

    if (cfg && cfg.responseCompressionEnabled === false && !data?.hasHistoricalRecords) {
      return h('div', { className: 'tl-empty' },
        h('div', { className: 'tl-empty-title' }, tr(t, 'stateCompOffTitle')),
        h('p', { className: 'tl-empty-desc' }, tr(t, 'stateCompOffDesc')),
        h('div', { className: 'tl-empty-actions' },
          h(ActionButton, { onClick: onOpenDiagnostics }, tr(t, 'viewDiagnostics')),
        ),
      )
    }

    if (cfg && cfg.dryRun && !data?.hasHistoricalRecords) {
      return h('div', { className: 'tl-empty' },
        h('div', { className: 'tl-empty-title' }, tr(t, 'stateDryRunTitle')),
        h('p', { className: 'tl-empty-desc' }, tr(t, 'stateDryRunDesc')),
        h('div', { className: 'tl-empty-actions' },
          h(ActionButton, { onClick: onOpenDiagnostics }, tr(t, 'viewDiagnostics')),
          h(ActionButton, { onClick: onRefresh }, tr(t, 'refreshData')),
        ),
      )
    }

    if (cfg && cfg.statsEnabled === false && !data?.hasHistoricalRecords) {
      return h('div', { className: 'tl-empty' },
        h('div', { className: 'tl-empty-title' }, tr(t, 'stateStatsOffTitle')),
        h('p', { className: 'tl-empty-desc' }, tr(t, 'stateStatsOffDesc')),
        h('div', { className: 'tl-empty-actions' },
          h(ActionButton, { onClick: onOpenDiagnostics }, tr(t, 'viewDiagnostics')),
        ),
      )
    }

    if (data?.range === 'today' && data?.hasHistoricalRecords) {
      return h('div', { className: 'tl-empty' },
        h('div', { className: 'tl-empty-title' }, tr(t, 'stateTodayEmptyTitle')),
        h('p', { className: 'tl-empty-desc' }, tr(t, 'stateTodayEmptyDesc')),
        h('div', { className: 'tl-empty-actions' },
          h(ActionButton, { variant: 'primary', onClick: () => onSwitchRange('7d') }, tr(t, 'switchTo7d')),
          h(ActionButton, { onClick: () => onSwitchRange('all') }, tr(t, 'switchToAll')),
        ),
      )
    }

    return h('div', { className: 'tl-empty' },
      h('div', { className: 'tl-empty-title' }, tr(t, 'stateFirstUseTitle')),
      h('ol', { className: 'tl-empty-steps' },
        h('li', null, tr(t, 'stateFirstUseStep1')),
        h('li', null, tr(t, 'stateFirstUseStep2')),
        h('li', null, tr(t, 'stateFirstUseStep3')),
      ),
      h('div', { className: 'tl-empty-actions' },
        h(ActionButton, { onClick: onOpenDiagnostics }, tr(t, 'viewDiagnostics')),
        h(ActionButton, { variant: 'primary', onClick: onRefresh }, tr(t, 'refreshData')),
      ),
    )
  }

  return function SessionList({
    data,
    sessions,
    total,
    hasMore,
    loadingMore,
    sort,
    onChangeSort,
    searchInput,
    onChangeSearch,
    activeBucketLabel,
    onClearBucket,
    onClearAllFilters,
    onSwitchRange,
    expandedIds,
    detailsBySession,
    onToggleExpand,
    onOpenDiff,
    canOpenSession,
    onOpenSession,
    onLoadMore,
    onOpenDiagnostics,
    onRetryInit,
    onRefresh,
    t,
  }) {
    const hasActiveFilter = Boolean(activeBucketLabel || (searchInput && searchInput.trim().length > 0))
    const remaining = Math.max(0, total - sessions.length)

    return h('section', { className: 'tl-card tl-sessions', 'aria-label': tr(t, 'sessionsTitle') },
      h('div', { className: 'tl-sessions-head' },
        h('div', { className: 'tl-sessions-head-left' },
          h('h2', { className: 'tl-section-title' }, tr(t, 'sessionsTitle')),
          h('span', { className: 'tl-count-pill' }, tr(t, 'sessionsCount', { count: formatInt(total) })),
          activeBucketLabel ? h('span', { className: 'tl-filter-chip' },
            tr(t, 'filterBucket', { label: activeBucketLabel }),
            h('button', {
              type: 'button',
              className: 'tl-filter-chip-x',
              'aria-label': tr(t, 'clearFilter'),
              onClick: onClearBucket,
            }, h(icons.CloseIcon, { size: 11 })),
          ) : null,
        ),
        h('div', { className: 'tl-sessions-controls' },
          h('div', { className: 'tl-sort-group', role: 'group', 'aria-label': tr(t, 'sortLabel') },
            h('button', {
              type: 'button',
              className: sort === 'recent' ? 'tl-sort-btn is-active' : 'tl-sort-btn',
              'aria-pressed': sort === 'recent' ? 'true' : 'false',
              onClick: () => onChangeSort('recent'),
            }, tr(t, 'sortRecent')),
            h('button', {
              type: 'button',
              className: sort === 'saved' ? 'tl-sort-btn is-active' : 'tl-sort-btn',
              'aria-pressed': sort === 'saved' ? 'true' : 'false',
              onClick: () => onChangeSort('saved'),
            }, tr(t, 'sortSaved')),
          ),
          h('div', { className: 'tl-search' },
            h('span', { className: 'tl-search-icon' }, h(icons.SearchIcon, { size: 13 })),
            h('input', {
              type: 'text',
              className: 'tl-search-input',
              value: searchInput,
              placeholder: tr(t, 'searchPlaceholder'),
              'aria-label': tr(t, 'searchPlaceholder'),
              onChange: (event) => onChangeSearch(event.target.value),
            }),
            searchInput ? h('button', {
              type: 'button',
              className: 'tl-search-clear',
              'aria-label': tr(t, 'searchClear'),
              onClick: () => onChangeSearch(''),
            }, h(icons.CloseIcon, { size: 12 })) : null,
          ),
        ),
      ),

      sessions.length === 0
        ? renderEmptyState({
            data,
            hasActiveFilter,
            onClearFilter: onClearAllFilters,
            onSwitchRange,
            onOpenDiagnostics,
            onRetryInit,
            onRefresh,
            t,
          })
        : h('div', { className: 'tl-session-rows' },
            sessions.map((session) => {
              const isExpanded = expandedIds.has(session.sessionId)
              const detailState = detailsBySession[session.sessionId]
              const displayTitle = session.displayTitle
                || session.title
                || (session.unscoped ? tr(t, 'unscopedSession') : shortSessionId(session.sessionId))
              const metaParts = []
              if (session.project) metaParts.push(session.project)
              if (session.branch) metaParts.push(session.branch)
              if (!session.unscoped) metaParts.push(shortSessionId(session.sessionId))
              const linkable = !session.unscoped && typeof canOpenSession === 'function' && canOpenSession(session.sessionId)

              return h('div', {
                key: session.sessionId,
                className: isExpanded ? 'tl-session-item is-expanded' : 'tl-session-item',
              },
              h('button', {
                type: 'button',
                className: 'tl-session-row',
                'aria-expanded': isExpanded ? 'true' : 'false',
                onClick: () => onToggleExpand(session.sessionId),
              },
              h('div', { className: 'tl-session-main' },
                h('div', { className: 'tl-session-title', title: session.unscoped ? undefined : `${displayTitle} (${session.sessionId})` }, displayTitle),
                h('div', { className: 'tl-session-meta' },
                  metaParts.length > 0 ? h('span', { className: 'tl-session-meta-path' }, metaParts.join(' · ')) : null,
                  h('span', null, formatDateTime(session.lastActiveAt)),
                  h('span', null, tr(t, 'sessionOptimizations', { count: formatInt(session.callCount) })),
                ),
              ),
              h('div', { className: 'tl-session-stats' },
                h('div', { className: 'tl-session-stats-top' },
                  h('span', { className: 'tl-session-saved' }, tr(t, 'sessionSaved', { tokens: formatCompact(session.savedTokens) })),
                  h('span', { className: 'tl-rate-badge' }, formatPercent(session.savingsRate, 0)),
                ),
                h('div', { className: 'tl-session-tokens' }, `${formatCompact(session.beforeTokens)} → ${formatCompact(session.afterTokens)}`),
              ),
              h('span', { className: isExpanded ? 'tl-chevron is-open' : 'tl-chevron' }, h(icons.ChevronDownIcon, { size: 14 })),
              ),

              isExpanded ? h('div', { className: 'tl-session-detail' },
                detailState?.loading
                  ? h('div', { className: 'tl-detail-state' }, tr(t, 'loadingDetails'))
                  : detailState?.error
                    ? h('div', { className: 'tl-detail-state tl-detail-state--error' }, tr(t, 'detailsError', { message: detailState.error }))
                    : detailState?.data
                      ? h(React.Fragment, null,
                          h('div', { className: 'tl-detail-summary' },
                            h('div', { className: 'tl-detail-summary-text' },
                              h('strong', null, tr(t, 'sessionSummary', {
                                tokens: formatInt(detailState.data.savedTokens),
                                bytes: formatBytes(detailState.data.savedBytes),
                              })),
                              h('span', { className: 'tl-detail-breakdown' },
                                Object.entries(detailState.data.byOperation || {})
                                  .map(([op, cnt]) => `${operationLabel(t, op)} ${cnt}`)
                                  .join(' · '),
                              ),
                            ),
                            linkable ? h('button', {
                              type: 'button',
                              className: 'tl-link-btn',
                              onClick: (event) => {
                                event.stopPropagation()
                                onOpenSession(session.sessionId)
                              },
                            }, tr(t, 'openSession'), h(icons.ExternalIcon, { size: 12 })) : null,
                          ),
                          detailState.data.items.length === 0
                            ? h('div', { className: 'tl-detail-state' }, tr(t, 'detailsEmpty'))
                            : h('div', { className: 'tl-call-list' },
                                detailState.data.items.map((item) => h('button', {
                                  key: item.recordKey,
                                  type: 'button',
                                  className: 'tl-call-row',
                                  onClick: () => onOpenDiff(item),
                                },
                                h('div', { className: 'tl-call-top' },
                                  h('span', { className: 'tl-call-op' }, `${operationLabel(t, item.operation)} #${item.seqIndex}`),
                                  item.stageCount > 1
                                    ? h('span', { className: 'tl-stage-tag' }, tr(t, 'stages', { count: item.stageCount }))
                                    : null,
                                  h('span', { className: 'tl-call-meta' }, formatClock(item.timestampMs)),
                                  item.hasText
                                    ? h('span', { className: 'tl-call-meta' }, `${tr(t, 'linesUnit', { count: item.beforeLines })} → ${tr(t, 'linesUnit', { count: item.afterLines })}`)
                                    : null,
                                  h('span', { className: 'tl-call-meta' }, `${formatBytes(item.beforeBytes)} → ${formatBytes(item.afterBytes)}`),
                                ),
                                h('div', { className: 'tl-call-bottom' },
                                  h('span', { className: 'tl-call-preview tl-mono' }, item.preview || tr(t, 'emptyText')),
                                  h('span', { className: 'tl-call-metrics' },
                                    h('span', { className: 'tl-call-tokens' }, `${formatCompact(item.beforeTokens)} → ${formatCompact(item.afterTokens)}`),
                                    h('span', { className: 'tl-call-pct' }, `-${formatPercent(item.savingsRate, 1)}`),
                                    h('span', { className: 'tl-call-compare' }, tr(t, 'compare'), h(icons.ChevronRightIcon, { size: 12 })),
                                  ),
                                ),
                                )),
                              ),
                        )
                      : null,
              ) : null,
              )
            }),
            hasMore ? h('div', { className: 'tl-load-more' },
              h(ActionButton, { onClick: onLoadMore, disabled: loadingMore },
                loadingMore ? tr(t, 'syncing') : tr(t, 'loadMore', { count: formatInt(remaining) }),
              ),
            ) : null,
          ),
    )
  }
}
