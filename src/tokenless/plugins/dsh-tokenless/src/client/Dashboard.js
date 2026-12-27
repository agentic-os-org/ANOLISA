/**
 * Root single-page Tokenless statistics dashboard rendered inside DSH's `main`
 * keyed slot.
 */
import { createTrendChart } from './Chart.js'
import { createDiagnosticsModal } from './DiagnosticsModal.js'
import { createDiffDrawer } from './DiffDrawer.js'
import {
  buildMarkdownReport,
  formatBytes,
  formatClock,
  formatCompact,
  formatContexts,
  formatInt,
  formatPercent,
  isReactComponent,
  tr,
} from './format.js'
import { createSessionList } from './SessionList.js'
import { createStorageModal } from './StorageModal.js'

const SORT_STORAGE_KEY = 'dsh.tokenless.sort'
const PAGE_SIZE = 20
const PREPARING_POLL_MS = 1500
const SEARCH_DEBOUNCE_MS = 220

function readSavedSort() {
  try {
    const val = typeof localStorage !== 'undefined' ? localStorage.getItem(SORT_STORAGE_KEY) : null
    return val === 'saved' ? 'saved' : 'recent'
  } catch {
    return 'recent'
  }
}

function saveSort(value) {
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(SORT_STORAGE_KEY, value)
  } catch {
    // Ignore storage quota / private mode restrictions.
  }
}

function triggerDownload(filename, content) {
  if (typeof document === 'undefined' || typeof Blob === 'undefined' || typeof URL?.createObjectURL !== 'function') {
    return false
  }
  const blob = new Blob([content], { type: 'text/markdown;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
  return true
}

export function createDashboard(React, ReactDOM, icons, primitives) {
  const h = React.createElement
  const { useState, useEffect, useRef, useCallback, useMemo } = React
  const { Button, SegmentedControl, MenuItemButton } = primitives

  const TrendChart = createTrendChart(React)
  const SessionList = createSessionList(React, icons, primitives)
  const DiffDrawer = createDiffDrawer(React, ReactDOM, icons, primitives)
  const DiagnosticsModal = createDiagnosticsModal(React, primitives)
  const StorageModal = createStorageModal(React, primitives)

  return function TokenlessDashboard({
    t,
    api,
    subscribeReset,
    subscribeStores,
    getSessionTitles,
    canOpenSession,
    onOpenSession,
  }) {
    const [range, setRange] = useState('today')
    const [bucketKey, setBucketKey] = useState(undefined)
    const [sort, setSort] = useState(readSavedSort)
    const [searchInput, setSearchInput] = useState('')
    const [searchQuery, setSearchQuery] = useState('')

    const [data, setData] = useState(null)
    const [sessions, setSessions] = useState([])
    const [loading, setLoading] = useState(true)
    const [loadingMore, setLoadingMore] = useState(false)
    const [loadError, setLoadError] = useState(null)

    const [expandedIds, setExpandedIds] = useState(() => new Set())
    const [detailsBySession, setDetailsBySession] = useState({})

    const [menuOpen, setMenuOpen] = useState(false)
    const menuRef = useRef(null)

    const [diagOpen, setDiagOpen] = useState(false)
    const [diagLoading, setDiagLoading] = useState(false)
    const [diagError, setDiagError] = useState(null)
    const [diagData, setDiagData] = useState(null)

    const [storageOpen, setStorageOpen] = useState(false)

    const [diffState, setDiffState] = useState({ open: false, loading: false, error: null, diff: null })
    const [toast, setToast] = useState(null)
    const [storeTick, setStoreTick] = useState(0)

    const requestSeqRef = useRef(0)
    const expandedIdsRef = useRef(expandedIds)
    expandedIdsRef.current = expandedIds

    const showToast = useCallback((message) => {
      setToast(message)
      setTimeout(() => setToast((prev) => (prev === message ? null : prev)), 2600)
    }, [])

    useEffect(() => {
      const timer = setTimeout(() => setSearchQuery(searchInput.trim()), SEARCH_DEBOUNCE_MS)
      return () => clearTimeout(timer)
    }, [searchInput])

    const fetchDashboard = useCallback(async ({ offset = 0, append = false } = {}) => {
      const seq = ++requestSeqRef.current
      if (append) setLoadingMore(true)
      else setLoading(true)
      setLoadError(null)
      try {
        const res = await api.dashboard({
          range,
          bucketKey,
          sort,
          search: searchQuery || undefined,
          offset,
          limit: PAGE_SIZE,
          sessionTitles: searchQuery && typeof getSessionTitles === 'function' ? getSessionTitles() : undefined,
        })
        if (seq !== requestSeqRef.current) return
        setData(res)
        setSessions((prev) => (append ? [...prev, ...(res.sessions?.items || [])] : (res.sessions?.items || [])))
        if (!append) {
          setDetailsBySession({})
          for (const sid of expandedIdsRef.current) {
            api.sessionDetails({ sessionId: sid, range, bucketKey })
              .then((detail) => {
                if (seq === requestSeqRef.current) {
                  setDetailsBySession((prev) => ({ ...prev, [sid]: { loading: false, data: detail } }))
                }
              })
              .catch(() => {})
          }
        }
      } catch (err) {
        if (seq !== requestSeqRef.current) return
        setLoadError(err instanceof Error ? err.message : String(err))
      } finally {
        if (seq === requestSeqRef.current) {
          setLoading(false)
          setLoadingMore(false)
        }
      }
    }, [api, range, bucketKey, sort, searchQuery, getSessionTitles])

    useEffect(() => {
      fetchDashboard({ offset: 0, append: false })
    }, [fetchDashboard])

    useEffect(() => {
      if (typeof subscribeReset !== 'function') return undefined
      return subscribeReset(() => {
        fetchDashboard({ offset: 0, append: false })
      })
    }, [subscribeReset, fetchDashboard])

    useEffect(() => {
      if (typeof subscribeStores !== 'function') return undefined
      return subscribeStores(() => setStoreTick((n) => n + 1))
    }, [subscribeStores])

    // Auto-refresh while the bundled CLI is still extracting on first run.
    const binStatus = data?.binaryStatus?.status
    useEffect(() => {
      if (binStatus !== 'preparing') return undefined
      const timer = setTimeout(() => {
        fetchDashboard({ offset: 0, append: false })
      }, PREPARING_POLL_MS)
      return () => clearTimeout(timer)
    }, [binStatus, data?.syncedAt, fetchDashboard])

    // Close overflow menu on outside click or Escape.
    useEffect(() => {
      if (!menuOpen) return undefined
      const onPointer = (event) => {
        if (menuRef.current && !menuRef.current.contains(event.target)) setMenuOpen(false)
      }
      const onKey = (event) => {
        if (event.key === 'Escape') setMenuOpen(false)
      }
      document.addEventListener('mousedown', onPointer)
      window.addEventListener('keydown', onKey)
      return () => {
        document.removeEventListener('mousedown', onPointer)
        window.removeEventListener('keydown', onKey)
      }
    }, [menuOpen])

    const loadSessionDetails = useCallback(async (sessionId) => {
      setDetailsBySession((prev) => ({ ...prev, [sessionId]: { loading: true } }))
      try {
        const res = await api.sessionDetails({ sessionId, range, bucketKey })
        setDetailsBySession((prev) => ({ ...prev, [sessionId]: { loading: false, data: res } }))
      } catch (err) {
        setDetailsBySession((prev) => ({
          ...prev,
          [sessionId]: { loading: false, error: err instanceof Error ? err.message : String(err) },
        }))
      }
    }, [api, range, bucketKey])

    const handleToggleExpand = useCallback((sessionId) => {
      setExpandedIds((prev) => {
        const next = new Set(prev)
        if (next.has(sessionId)) {
          next.delete(sessionId)
        } else {
          next.add(sessionId)
          if (!detailsBySession[sessionId]?.data && !detailsBySession[sessionId]?.loading) {
            loadSessionDetails(sessionId)
          }
        }
        return next
      })
    }, [detailsBySession, loadSessionDetails])

    const handleOpenDiff = useCallback(async (item) => {
      setDiffState({ open: true, loading: true, error: null, diff: null })
      try {
        const res = await api.recordDiff({ dbId: item.dbId, id: item.id, lastId: item.lastId })
        setDiffState({ open: true, loading: false, error: null, diff: res })
      } catch (err) {
        setDiffState({
          open: true,
          loading: false,
          error: err instanceof Error ? err.message : String(err),
          diff: null,
        })
      }
    }, [api])

    const runDiagnostics = useCallback(async () => {
      setDiagLoading(true)
      setDiagError(null)
      try {
        const res = await api.diagnostics()
        setDiagData(res)
      } catch (err) {
        setDiagError(err instanceof Error ? err.message : String(err))
      } finally {
        setDiagLoading(false)
      }
    }, [api])

    const handleOpenDiagnostics = useCallback(() => {
      setMenuOpen(false)
      setDiagOpen(true)
      runDiagnostics()
    }, [runDiagnostics])

    const handleRetryInit = useCallback(async () => {
      try {
        await api.retryInit()
      } catch {
        // Updated status is fetched immediately below.
      }
      await fetchDashboard({ offset: 0, append: false })
      if (diagOpen) await runDiagnostics()
    }, [api, fetchDashboard, diagOpen, runDiagnostics])

    const handleChangeRange = useCallback((nextRange) => {
      setRange(nextRange)
      setBucketKey(undefined)
      setExpandedIds(new Set())
    }, [])

    const handleChangeSort = useCallback((nextSort) => {
      setSort(nextSort)
      saveSort(nextSort)
    }, [])

    const handleToggleBucket = useCallback((key) => {
      setBucketKey((prev) => (prev === key ? undefined : key))
    }, [])

    const handleClearAllFilters = useCallback(() => {
      setBucketKey(undefined)
      setSearchInput('')
      setSearchQuery('')
    }, [])

    const liveTitles = useMemo(
      () => (typeof getSessionTitles === 'function' ? getSessionTitles() : {}),
      [getSessionTitles, storeTick, data?.syncedAt],
    )
    const decoratedSessions = useMemo(
      () => sessions.map((s) => ({
        ...s,
        displayTitle: liveTitles[s.sessionId] || s.title,
      })),
      [sessions, liveTitles],
    )

    const handleExport = useCallback(() => {
      setMenuOpen(false)
      if (!data) return
      const rangeLabel = tr(t, range === 'today' ? 'rangeToday' : (range === '7d' ? 'range7d' : 'rangeAll'))
      const md = buildMarkdownReport({ data, sessions: decoratedSessions, rangeLabel, t })
      const dateStamp = new Date(data.syncedAt || Date.now()).toISOString().slice(0, 10)
      if (triggerDownload(`tokenless-report-${range}-${dateStamp}.md`, md)) {
        showToast(tr(t, 'exportSuccess'))
      }
    }, [data, decoratedSessions, range, t, showToast])

    // Derive top-bar status pill honestly from live host state.
    const statusInfo = (() => {
      const cfg = data?.configState
      if (binStatus === 'preparing') return { tone: 'info', label: tr(t, 'statusPreparing') }
      if (binStatus === 'failed' || binStatus === 'unsupported' || loadError || (data?.scope?.errors?.length > 0)) {
        return { tone: 'error', label: tr(t, 'statusError') }
      }
      if (cfg?.responseCompressionEnabled === false) return { tone: 'warn', label: tr(t, 'statusDisabled') }
      if (cfg?.dryRun) return { tone: 'warn', label: tr(t, 'statusDryRun') }
      if (cfg?.statsEnabled === false) return { tone: 'warn', label: tr(t, 'statusWarn') }
      return { tone: 'ok', label: tr(t, 'statusRunning') }
    })()

    const ov = data?.overview || {
      savedTokens: 0,
      beforeTokens: 0,
      afterTokens: 0,
      savingsRate: 0,
      callCount: 0,
      dedupToolCalls: 0,
      recordCount: 0,
      savedBytes: 0,
      equivalent128k: 0,
      dryRunExcludedCount: 0,
    }
    const savedPct = ov.beforeTokens > 0 ? Math.min(100, (ov.savedTokens / ov.beforeTokens) * 100) : 0
    const savedHeading = tr(t, range === 'today' ? 'savedToday' : (range === '7d' ? 'saved7d' : 'savedAll'))
    const granularityKey = data?.trend?.granularity === 'day'
      ? 'trendDay'
      : (data?.trend?.granularity === 'week'
          ? 'trendWeek'
          : (data?.trend?.granularity === 'month' ? 'trendMonth' : 'trendHour'))
    const activeBucket = bucketKey ? (data?.trend?.buckets || []).find((b) => b.key === bucketKey) : undefined
    const rangeOptions = [
      { value: 'today', label: tr(t, 'rangeToday') },
      { value: '7d', label: tr(t, 'range7d') },
      { value: 'all', label: tr(t, 'rangeAll') },
    ]

    return h('div', { className: 'tl-root' },
      h('div', { className: 'tl-scroll' },
        h('div', { className: 'tl-container' },
          // Top action bar
          h('header', { className: 'tl-header', 'data-window-drag': '' },
            h('div', { className: 'tl-header-left' },
              h('span', { className: 'tl-brand-icon' }, h(icons.TokenlessIcon, { size: 20 })),
              h('h1', { className: 'tl-title' }, tr(t, 'title')),
              h('button', {
                type: 'button',
                className: 'tl-status-pill',
                onClick: handleOpenDiagnostics,
                title: tr(t, 'menuDiagnostics'),
              },
              h('span', { className: `tl-status-dot tl-status-dot--${statusInfo.tone}` }),
              h('span', null, statusInfo.label),
              ),
              h('span', { className: 'tl-sync-text' },
                loading && !data
                  ? tr(t, 'syncing')
                  : (data?.syncedAt ? `· ${tr(t, 'syncedAt', { time: formatClock(data.syncedAt) })}` : ''),
              ),
            ),

            h('div', { className: 'tl-header-right' },
              isReactComponent(SegmentedControl)
                ? h(SegmentedControl, {
                    id: 'tokenless-range',
                    value: range,
                    options: rangeOptions,
                    onChange: handleChangeRange,
                    label: tr(t, 'rangeLabel'),
                    className: 'tl-range-control',
                  })
                : h('div', { className: 'tl-sort-group', role: 'tablist', 'aria-label': tr(t, 'rangeLabel') },
                    rangeOptions.map((opt) => h('button', {
                      key: opt.value,
                      type: 'button',
                      role: 'tab',
                      'aria-selected': range === opt.value ? 'true' : 'false',
                      className: range === opt.value ? 'tl-sort-btn is-active' : 'tl-sort-btn',
                      onClick: () => handleChangeRange(opt.value),
                    }, opt.label)),
                  ),

              isReactComponent(Button)
                ? h(Button, {
                    variant: 'toolbar',
                    size: 'sm',
                    icon: h(icons.RefreshIcon, { size: 15 }),
                    'aria-label': tr(t, 'refresh'),
                    title: tr(t, 'refresh'),
                    disabled: loading,
                    onClick: () => fetchDashboard({ offset: 0, append: false }),
                  })
                : h('button', {
                    type: 'button',
                    className: 'tl-icon-btn',
                    'aria-label': tr(t, 'refresh'),
                    disabled: loading,
                    onClick: () => fetchDashboard({ offset: 0, append: false }),
                  }, h(icons.RefreshIcon, { size: 15 })),

              h('div', { className: 'tl-menu-anchor', ref: menuRef },
                isReactComponent(Button)
                  ? h(Button, {
                      variant: 'toolbar',
                      size: 'sm',
                      icon: h(icons.MoreIcon, { size: 15 }),
                      'aria-label': tr(t, 'moreActions'),
                      'aria-expanded': menuOpen ? 'true' : 'false',
                      'aria-haspopup': 'menu',
                      onClick: () => setMenuOpen((o) => !o),
                    })
                  : h('button', {
                      type: 'button',
                      className: 'tl-icon-btn',
                      'aria-label': tr(t, 'moreActions'),
                      'aria-expanded': menuOpen ? 'true' : 'false',
                      onClick: () => setMenuOpen((o) => !o),
                    }, h(icons.MoreIcon, { size: 15 })),
                menuOpen ? h('div', { className: 'tl-menu', role: 'menu' },
                  isReactComponent(MenuItemButton)
                    ? h(React.Fragment, null,
                        h(MenuItemButton, { icon: h(icons.ActivityIcon, { size: 14 }), onSelect: handleOpenDiagnostics }, tr(t, 'menuDiagnostics')),
                        h(MenuItemButton, { icon: h(icons.DownloadIcon, { size: 14 }), disabled: !data, onSelect: handleExport }, tr(t, 'menuExport')),
                        h(MenuItemButton, {
                          icon: h(icons.TrashIcon, { size: 14 }),
                          separatorBefore: true,
                          onSelect: () => {
                            setMenuOpen(false)
                            setStorageOpen(true)
                          },
                        }, tr(t, 'menuStorage')),
                      )
                    : h(React.Fragment, null,
                        h('button', { type: 'button', role: 'menuitem', className: 'tl-menu-item', onClick: handleOpenDiagnostics }, tr(t, 'menuDiagnostics')),
                        h('button', { type: 'button', role: 'menuitem', className: 'tl-menu-item', disabled: !data, onClick: handleExport }, tr(t, 'menuExport')),
                        h('button', {
                          type: 'button',
                          role: 'menuitem',
                          className: 'tl-menu-item tl-menu-item--sep',
                          onClick: () => {
                            setMenuOpen(false)
                            setStorageOpen(true)
                          },
                        }, tr(t, 'menuStorage')),
                      ),
                ) : null,
              ),
            ),
          ),

          // Contextual banners for dry-run, load error, or disabled stats
          loadError ? h('div', { className: 'tl-banner tl-banner--error', role: 'alert' },
            tr(t, 'loadError', { message: loadError }),
          ) : null,
          data?.configState?.dryRun && ov.dryRunExcludedCount > 0 ? h('div', { className: 'tl-banner tl-banner--warn' },
            tr(t, 'stateDryRunBanner', { count: formatInt(ov.dryRunExcludedCount) }),
          ) : null,

          // 5:7 equal-height overview row
          h('div', { className: 'tl-overview-grid' },
            h('section', { className: 'tl-card tl-kpi-card', 'aria-label': savedHeading },
              h('div', { className: 'tl-card-head' },
                h('span', { className: 'tl-card-label' }, savedHeading),
                h('span', { className: 'tl-rate-text' }, tr(t, 'savingsRate', { rate: formatPercent(ov.savingsRate, 0) })),
              ),
              h('div', { className: 'tl-kpi-hero' },
                h('span', { className: 'tl-kpi-number' }, formatInt(ov.savedTokens)),
                h('span', { className: 'tl-kpi-unit' }, 'tokens'),
              ),
              h('div', { className: 'tl-kpi-sub' }, tr(t, 'beforeAfter', {
                before: formatCompact(ov.beforeTokens),
                after: formatCompact(ov.afterTokens),
              })),
              h('div', { className: 'tl-bar', role: 'progressbar', 'aria-valuenow': Math.round(savedPct), 'aria-valuemin': 0, 'aria-valuemax': 100 },
                h('div', { className: 'tl-bar-fill', style: { width: `${savedPct}%` } }),
              ),
              h('div', { className: 'tl-kpi-metrics' },
                h('div', {
                  className: 'tl-kpi-metric',
                  title: tr(t, 'metricRecordsHint', { records: formatInt(ov.recordCount), tools: formatInt(ov.dedupToolCalls) }),
                },
                h('span', { className: 'tl-kpi-metric-label' }, tr(t, 'metricCalls')),
                h('span', { className: 'tl-kpi-metric-val' }, tr(t, 'metricCallsUnit', { count: formatInt(ov.callCount) })),
                (ov.recordCount !== ov.callCount || ov.dedupToolCalls !== ov.callCount)
                  ? h('span', { className: 'tl-kpi-metric-note' }, tr(t, 'metricRecordsHint', { records: formatInt(ov.recordCount), tools: formatInt(ov.dedupToolCalls) }))
                  : null,
                ),
                h('div', { className: 'tl-kpi-metric' },
                  h('span', { className: 'tl-kpi-metric-label' }, tr(t, 'metricBytes')),
                  h('span', { className: 'tl-kpi-metric-val' }, formatBytes(ov.savedBytes)),
                ),
                h('div', { className: 'tl-kpi-metric' },
                  h('span', { className: 'tl-kpi-metric-label' }, tr(t, 'metricContext')),
                  h('span', { className: 'tl-kpi-metric-val' }, tr(t, 'metricContextUnit', { count: formatContexts(ov.equivalent128k) })),
                ),
              ),
            ),

            h('section', { className: 'tl-card tl-trend-card', 'aria-label': tr(t, 'trendTitle') },
              h('div', { className: 'tl-card-head' },
                h('div', { className: 'tl-trend-head-left' },
                  h('span', { className: 'tl-card-label' }, tr(t, 'trendTitle')),
                  h('span', { className: 'tl-card-meta' }, tr(t, granularityKey)),
                ),
                h('div', { className: 'tl-trend-legend' },
                  h('span', { className: 'tl-legend-item' }, h('i', { className: 'tl-dot tl-dot--saved' }), tr(t, 'trendSaved')),
                  h('span', { className: 'tl-legend-item' }, h('i', { className: 'tl-dot tl-dot--sent' }), tr(t, 'trendSent')),
                ),
              ),
              h(TrendChart, {
                trend: data?.trend,
                activeBucketKey: bucketKey,
                onToggleBucket: handleToggleBucket,
                t,
              }),
            ),
          ),

          // Full-width session details list
          h(SessionList, {
            data,
            sessions: decoratedSessions,
            total: data?.sessions?.total || 0,
            hasMore: Boolean(data?.sessions?.hasMore),
            loadingMore,
            sort,
            onChangeSort: handleChangeSort,
            searchInput,
            onChangeSearch: setSearchInput,
            activeBucketLabel: activeBucket?.label,
            onClearBucket: () => setBucketKey(undefined),
            onClearAllFilters: handleClearAllFilters,
            onSwitchRange: handleChangeRange,
            expandedIds,
            detailsBySession,
            onToggleExpand: handleToggleExpand,
            onOpenDiff: handleOpenDiff,
            canOpenSession,
            onOpenSession,
            onLoadMore: () => fetchDashboard({ offset: sessions.length, append: true }),
            onOpenDiagnostics: handleOpenDiagnostics,
            onRetryInit: handleRetryInit,
            onRefresh: () => fetchDashboard({ offset: 0, append: false }),
            t,
          }),

          // Scope & accuracy disclaimer
          h('footer', { className: 'tl-footer' },
            h('span', null, tr(t, 'disclaimer')),
            data?.scope ? h('span', { className: 'tl-mono' },
              tr(t, 'scopeSummary', {
                agentId: data.scope.agentId,
                count: data.scope.existingCount,
              }),
              data.scope.truncated ? tr(t, 'scopeTruncated') : null,
            ) : null,
          ),
        ),
      ),

      toast ? h('div', { className: 'tl-toast', role: 'status' }, toast) : null,

      h(DiffDrawer, {
        open: diffState.open,
        loading: diffState.loading,
        error: diffState.error,
        diff: diffState.diff,
        onClose: () => setDiffState((prev) => ({ ...prev, open: false })),
        t,
      }),

      h(DiagnosticsModal, {
        open: diagOpen,
        loading: diagLoading,
        error: diagError,
        data: diagData,
        onClose: () => setDiagOpen(false),
        onRecheck: runDiagnostics,
        onRetryInit: handleRetryInit,
        t,
      }),

      h(StorageModal, {
        open: storageOpen,
        agentId: data?.scope?.agentId || 'dsh',
        api,
        onClose: () => setStorageOpen(false),
        onCleaned: () => {
          setExpandedIds(new Set())
          setDetailsBySession({})
          fetchDashboard({ offset: 0, append: false })
        },
        t,
      }),
    )
  }
}
