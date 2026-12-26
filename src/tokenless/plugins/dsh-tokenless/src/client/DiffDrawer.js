/**
 * Slide-over diff drawer showing full compressed (sent to model) and original
 * outputs with copy buttons, segmented expansion for long text, and a trimmed
 * text notice. Rendered via portal so closing preserves list state and scroll.
 */
import {
  buildDiffSummary,
  copyText,
  formatBytes,
  formatDateTime,
  formatInt,
  formatPercent,
  isReactComponent,
  operationLabel,
  tr,
} from './format.js'

const LINES_PER_CHUNK = 200

export function createDiffDrawer(React, ReactDOM, icons, primitives) {
  const h = React.createElement
  const { useState, useEffect, useMemo } = React
  const { Button, writeClipboard } = primitives

  function CodeSection({ title, text, trimmed, emptyLabel, t }) {
    const [visibleLines, setVisibleLines] = useState(LINES_PER_CHUNK)
    const [copied, setCopied] = useState(false)

    useEffect(() => {
      setVisibleLines(LINES_PER_CHUNK)
      setCopied(false)
    }, [text])

    const lines = useMemo(() => (typeof text === 'string' ? text.split('\n') : []), [text])
    const remaining = Math.max(0, lines.length - visibleLines)
    const displayed = remaining > 0 ? lines.slice(0, visibleLines).join('\n') : (text ?? '')

    async function handleCopy() {
      if (typeof text !== 'string') return
      const ok = await copyText(text, writeClipboard)
      if (ok) {
        setCopied(true)
        setTimeout(() => setCopied(false), 1800)
      }
    }

    return h('div', { className: 'tl-code-section' },
      h('div', { className: 'tl-code-head' },
        h('span', { className: 'tl-code-title' }, title),
        typeof text === 'string'
          ? h('button', { type: 'button', className: 'tl-copy-btn', onClick: handleCopy },
              h(copied ? icons.CheckIcon : icons.CopyIcon, { size: 12 }),
              tr(t, copied ? 'copied' : 'copy'),
            )
          : null,
      ),
      trimmed
        ? h('div', { className: 'tl-trimmed-notice' }, tr(t, 'textTrimmedNotice'))
        : h(React.Fragment, null,
            h('pre', { className: 'tl-code-block tl-mono' }, displayed.length > 0 ? displayed : emptyLabel),
            remaining > 0
              ? h('div', { className: 'tl-code-expand' },
                  h('button', {
                    type: 'button',
                    className: 'tl-link-btn',
                    onClick: () => setVisibleLines((n) => n + LINES_PER_CHUNK),
                  }, tr(t, 'expandMore', { count: formatInt(remaining) })),
                  h('button', {
                    type: 'button',
                    className: 'tl-link-btn',
                    onClick: () => setVisibleLines(lines.length),
                  }, tr(t, 'expandAll')),
                )
              : null,
          ),
    )
  }

  return function DiffDrawer({ open, loading, error, diff, onClose, t }) {
    const [summaryCopied, setSummaryCopied] = useState(false)

    useEffect(() => {
      if (!open) return undefined
      const onKeyDown = (event) => {
        if (event.key === 'Escape') {
          event.stopPropagation()
          onClose()
        }
      }
      window.addEventListener('keydown', onKeyDown)
      return () => window.removeEventListener('keydown', onKeyDown)
    }, [open, onClose])

    useEffect(() => {
      setSummaryCopied(false)
    }, [diff?.dbId, diff?.id])

    if (!open) return null

    async function handleCopySummary() {
      if (!diff) return
      const ok = await copyText(buildDiffSummary(diff, t), writeClipboard)
      if (ok) {
        setSummaryCopied(true)
        setTimeout(() => setSummaryCopied(false), 1800)
      }
    }

    const content = h('div', { className: 'tl-drawer-root', role: 'presentation' },
      h('div', { className: 'tl-drawer-mask', 'aria-hidden': 'true', onClick: onClose }),
      h('aside', {
        className: 'tl-drawer',
        role: 'dialog',
        'aria-modal': 'true',
        'aria-label': tr(t, 'drawerTitle'),
      },
      h('div', { className: 'tl-drawer-head' },
        h('div', { className: 'tl-drawer-head-main' },
          h('div', { className: 'tl-drawer-badges' },
            diff ? h('span', { className: 'tl-badge' }, operationLabel(t, diff.operation)) : null,
            diff ? h('span', { className: 'tl-rate-badge' }, `-${formatPercent(diff.savingsRate, 1)}`) : null,
            diff ? h('span', { className: 'tl-drawer-id tl-mono' }, tr(t, 'recordId', { id: diff.id })) : null,
          ),
          h('h3', { className: 'tl-drawer-title' }, diff?.summary || tr(t, 'drawerTitle')),
          diff ? h('div', { className: 'tl-drawer-sub' },
            h('span', null, tr(t, 'strategy', { name: diff.strategy || diff.operation })),
            diff.timestampMs ? h('span', null, formatDateTime(diff.timestampMs)) : null,
          ) : null,
        ),
        h('button', {
          type: 'button',
          className: 'tl-icon-btn',
          'aria-label': tr(t, 'close'),
          onClick: onClose,
        }, h(icons.CloseIcon, { size: 15 })),
      ),

      h('div', { className: 'tl-drawer-body' },
        loading
          ? h('div', { className: 'tl-detail-state' }, tr(t, 'loadingDiff'))
          : error
            ? h('div', { className: 'tl-detail-state tl-detail-state--error' }, tr(t, 'diffError', { message: error }))
            : diff
              ? h(React.Fragment, null,
                  h('div', { className: 'tl-drawer-metrics' },
                    h('div', { className: 'tl-drawer-metric' },
                      h('div', { className: 'tl-drawer-metric-label' }, tr(t, 'colOriginal')),
                      h('div', { className: 'tl-drawer-metric-val' }, formatBytes(diff.beforeBytes)),
                      h('div', { className: 'tl-drawer-metric-sub' }, tr(t, 'linesUnit', { count: formatInt(diff.beforeLines) })),
                      h('div', { className: 'tl-drawer-metric-sub' }, `${formatInt(diff.beforeTokens)} tokens`),
                    ),
                    h('div', { className: 'tl-drawer-metric' },
                      h('div', { className: 'tl-drawer-metric-label' }, tr(t, 'colSent')),
                      h('div', { className: 'tl-drawer-metric-val' }, formatBytes(diff.afterBytes)),
                      h('div', { className: 'tl-drawer-metric-sub' }, tr(t, 'linesUnit', { count: formatInt(diff.afterLines) })),
                      h('div', { className: 'tl-drawer-metric-sub' }, `${formatInt(diff.afterTokens)} tokens`),
                    ),
                    h('div', { className: 'tl-drawer-metric tl-drawer-metric--accent' },
                      h('div', { className: 'tl-drawer-metric-label' }, tr(t, 'colSaved')),
                      h('div', { className: 'tl-drawer-metric-val' }, formatInt(diff.savedTokens)),
                      h('div', { className: 'tl-drawer-metric-sub' }, formatPercent(diff.savingsRate, 1)),
                    ),
                  ),
                  h(CodeSection, {
                    title: tr(t, 'sectionCompressed'),
                    text: diff.afterText,
                    trimmed: diff.afterTextTrimmed,
                    emptyLabel: tr(t, 'emptyText'),
                    t,
                  }),
                  h(CodeSection, {
                    title: tr(t, 'sectionOriginal'),
                    text: diff.beforeText,
                    trimmed: diff.textTrimmed,
                    emptyLabel: tr(t, 'emptyText'),
                    t,
                  }),
                )
              : null,
      ),

      h('div', { className: 'tl-drawer-foot' },
        isReactComponent(Button)
          ? h(React.Fragment, null,
              h(Button, { variant: 'outline', size: 'sm', disabled: !diff, onClick: handleCopySummary },
                tr(t, summaryCopied ? 'summaryCopied' : 'copySummary'),
              ),
              h(Button, { variant: 'primary', size: 'sm', onClick: onClose }, tr(t, 'close')),
            )
          : h(React.Fragment, null,
              h('button', { type: 'button', className: 'tl-btn tl-btn--outline', disabled: !diff, onClick: handleCopySummary },
                tr(t, summaryCopied ? 'summaryCopied' : 'copySummary'),
              ),
              h('button', { type: 'button', className: 'tl-btn tl-btn--primary', onClick: onClose }, tr(t, 'close')),
            ),
      ),
      ),
    )

    if (typeof document !== 'undefined' && typeof ReactDOM?.createPortal === 'function') {
      return ReactDOM.createPortal(content, document.body)
    }
    return content
  }
}
