/**
 * Continuous stacked bar chart for Tokenless savings trend.
 *
 * Each column's bottom segment represents tokens sent to the model (after),
 * its top segment represents saved tokens, and total height equals original
 * (before) tokens. Zero-data slots remain visible and interactive. Hovering
 * any part of a slot shows exact counts; clicking filters sessions to that
 * bucket (and clicking again clears the filter).
 */
import { formatCompact, formatInt, formatPercent, tr } from './format.js'

export function createTrendChart(React) {
  const h = React.createElement
  const { useState, useMemo } = React

  function chooseTickIndices(count) {
    if (count <= 0) return new Set()
    if (count <= 8) return new Set(Array.from({ length: count }, (_, i) => i))
    const step = Math.ceil(count / 7)
    const set = new Set([0, count - 1])
    for (let i = step; i < count - 1; i += step) {
      if (count - 1 - i >= Math.floor(step / 2)) set.add(i)
    }
    return set
  }

  return function TrendChart({ trend, activeBucketKey, onToggleBucket, t }) {
    const [hoveredIndex, setHoveredIndex] = useState(-1)
    const buckets = Array.isArray(trend?.buckets) ? trend.buckets : []
    const maxBefore = useMemo(
      () => buckets.reduce((max, b) => Math.max(max, Number(b.beforeTokens) || 0), 0),
      [buckets],
    )
    const ticks = useMemo(() => chooseTickIndices(buckets.length), [buckets.length])
    const hovered = hoveredIndex >= 0 && hoveredIndex < buckets.length ? buckets[hoveredIndex] : null

    if (buckets.length === 0) {
      return h('div', { className: 'tl-chart-empty' }, tr(t, 'trendEmpty'))
    }

    const tooltipAlign = hoveredIndex <= 1
      ? 'left'
      : (hoveredIndex >= buckets.length - 2 ? 'right' : 'center')
    const tooltipLeftPct = buckets.length === 1
      ? 50
      : ((hoveredIndex + 0.5) / buckets.length) * 100

    return h('div', {
      className: 'tl-chart',
      onMouseLeave: () => setHoveredIndex(-1),
    },
    hovered ? h('div', {
      className: `tl-chart-tooltip tl-chart-tooltip--${tooltipAlign}`,
      style: { left: `${Math.max(8, Math.min(92, tooltipLeftPct))}%` },
      role: 'status',
    },
    h('div', { className: 'tl-chart-tooltip-head' },
      h('span', null, hovered.label),
      hovered.beforeTokens > 0
        ? h('span', { className: 'tl-chart-tooltip-rate' }, formatPercent(hovered.savedTokens / hovered.beforeTokens, 1))
        : null,
    ),
    h('div', { className: 'tl-chart-tooltip-row' },
      h('span', null, h('i', { className: 'tl-dot tl-dot--saved' }), tr(t, 'trendSaved')),
      h('strong', null, formatInt(hovered.savedTokens)),
    ),
    h('div', { className: 'tl-chart-tooltip-row' },
      h('span', null, h('i', { className: 'tl-dot tl-dot--sent' }), tr(t, 'trendSent')),
      h('strong', null, formatInt(hovered.afterTokens)),
    ),
    h('div', { className: 'tl-chart-tooltip-row tl-chart-tooltip-row--muted' },
      h('span', null, tr(t, 'trendBefore')),
      h('span', null, `${formatCompact(hovered.beforeTokens)} · ${hovered.callCount}`),
    ),
    ) : null,

    h('div', { className: 'tl-chart-plot' },
      h('div', { className: 'tl-chart-grid', 'aria-hidden': 'true' },
        h('span', { className: 'tl-chart-gridline' }),
        h('span', { className: 'tl-chart-gridline' }),
        h('span', { className: 'tl-chart-gridline' }),
      ),
      maxBefore === 0
        ? h('div', { className: 'tl-chart-zero-hint' }, tr(t, 'trendEmpty'))
        : null,
      h('div', { className: 'tl-chart-bars', role: 'group', 'aria-label': tr(t, 'trendTitle') },
        buckets.map((bucket, idx) => {
          const totalPct = maxBefore > 0 ? (bucket.beforeTokens / maxBefore) * 100 : 0
          const savedPct = maxBefore > 0 ? (bucket.savedTokens / maxBefore) * 100 : 0
          const sentPct = maxBefore > 0 ? (bucket.afterTokens / maxBefore) * 100 : 0
          const isActive = activeBucketKey === bucket.key
          const isDimmed = Boolean(activeBucketKey) && !isActive
          const isHovered = hoveredIndex === idx
          const cls = [
            'tl-chart-slot',
            isActive ? 'is-active' : '',
            isDimmed ? 'is-dimmed' : '',
            isHovered ? 'is-hovered' : '',
            bucket.beforeTokens === 0 ? 'is-zero' : '',
          ].filter(Boolean).join(' ')
          return h('button', {
            key: bucket.key,
            type: 'button',
            className: cls,
            'aria-pressed': isActive ? 'true' : 'false',
            'aria-label': `${bucket.label}: ${formatInt(bucket.savedTokens)} saved / ${formatInt(bucket.beforeTokens)} original`,
            onMouseEnter: () => setHoveredIndex(idx),
            onFocus: () => setHoveredIndex(idx),
            onBlur: () => setHoveredIndex((prev) => (prev === idx ? -1 : prev)),
            onClick: () => onToggleBucket(bucket.key),
          },
          h('span', { className: 'tl-chart-bar-track' },
            totalPct > 0
              ? h('span', {
                  className: 'tl-chart-stack',
                  style: { height: `${Math.max(4, totalPct)}%` },
                },
                savedPct > 0
                  ? h('span', {
                      className: 'tl-chart-seg tl-chart-seg--saved',
                      style: { flexGrow: bucket.savedTokens },
                    })
                  : null,
                sentPct > 0
                  ? h('span', {
                      className: 'tl-chart-seg tl-chart-seg--sent',
                      style: { flexGrow: bucket.afterTokens },
                    })
                  : null,
              )
              : h('span', { className: 'tl-chart-stub' }),
          ),
          )
        }),
      ),
    ),

    h('div', { className: 'tl-chart-axis', 'aria-hidden': 'true' },
      buckets.map((bucket, idx) => h('span', {
        key: bucket.key,
        className: ticks.has(idx) ? 'tl-chart-tick is-visible' : 'tl-chart-tick',
      }, ticks.has(idx) ? bucket.label : '')),
    ),
    )
  }
}
