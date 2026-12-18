/**
 * Storage cleanup modal exposing the 5 agent-scoped actions with live impact
 * preview and explicit user confirmation.
 */
import { formatBytes, formatInt, isReactComponent, tr } from './format.js'

const ACTIONS = [
  { id: 'trim-text-30d', labelKey: 'storageActionTrim30', danger: false },
  { id: 'trim-text-all', labelKey: 'storageActionTrimAll', danger: false },
  { id: 'delete-30d', labelKey: 'storageActionDel30', danger: true },
  { id: 'delete-90d', labelKey: 'storageActionDel90', danger: true },
  { id: 'clear-all', labelKey: 'storageActionClearAll', danger: true },
]

/** Format a storage cleanup response, surfacing skipped databases and their reasons. */
export function formatCleanupResult(res, t) {
  const processed = Array.isArray(res?.processedDbs) ? res.processedDbs : []
  const skipped = Array.isArray(res?.skippedDbs) ? res.skippedDbs : []
  const reclaimed = processed.reduce((sum, d) => sum + (d.reclaimedBytes || 0), 0)
  const params = {
    updated: formatInt(res?.updatedRows || 0),
    deleted: formatInt(res?.deletedRows || 0),
    bytes: formatBytes(reclaimed),
  }
  if (skipped.length === 0) {
    return { tone: 'ok', text: tr(t, 'storageDone', params) }
  }
  const uniqueReasons = [...new Set(
    skipped
      .map((d) => (typeof d?.reason === 'string' ? d.reason.trim() : ''))
      .filter(Boolean),
  )]
  const skipParams = {
    ...params,
    skipped: formatInt(skipped.length),
    reasons: uniqueReasons.join('; ') || 'unknown',
  }
  return {
    tone: 'warn',
    text: tr(t, processed.length === 0 ? 'storageSkippedAll' : 'storageDonePartial', skipParams),
  }
}

export function createStorageModal(React, primitives) {
  const h = React.createElement
  const { useState, useEffect } = React
  const { Modal, Button } = primitives

  function renderBtn({ variant = 'outline', className = '', ...rest }, label) {
    if (isReactComponent(Button)) return h(Button, { size: 'sm', variant, className: className || undefined, ...rest }, label)
    return h('button', { type: 'button', className: `tl-btn tl-btn--${variant} ${className}`.trim(), ...rest }, label)
  }

  return function StorageModal({ open, agentId, api, onClose, onCleaned, t }) {
    const [selected, setSelected] = useState('trim-text-30d')
    const [preview, setPreview] = useState(null)
    const [loadingPreview, setLoadingPreview] = useState(false)
    const [previewError, setPreviewError] = useState(null)
    const [confirmed, setConfirmed] = useState(false)
    const [running, setRunning] = useState(false)
    const [resultMsg, setResultMsg] = useState(null)

    useEffect(() => {
      if (!open) return undefined
      let cancelled = false
      const controller = new AbortController()
      setConfirmed(false)
      setPreviewError(null)
      setLoadingPreview(true)
      api.storagePreview(selected, controller.signal)
        .then((res) => {
          if (!cancelled) setPreview(res)
        })
        .catch((err) => {
          if (!cancelled && err?.name !== 'AbortError') {
            setPreview(null)
            setPreviewError(err instanceof Error ? err.message : String(err))
          }
        })
        .finally(() => {
          if (!cancelled) setLoadingPreview(false)
        })
      return () => {
        cancelled = true
        controller.abort()
      }
    }, [open, selected, api])

    useEffect(() => {
      if (open) setResultMsg(null)
    }, [open])

    if (!open) return null

    async function handleExecute() {
      if (!confirmed || running || loadingPreview || !preview || preview.action !== selected) return
      setRunning(true)
      setPreviewError(null)
      setResultMsg(null)
      try {
        const targets = (preview.affectedDbs || []).map((d) => ({
          dbId: d.dbId,
          maxRowId: d.maxRowId,
          clearEpoch: d.clearEpoch,
          ...(d.maxRetrieveId !== undefined ? { maxRetrieveId: d.maxRetrieveId } : {}),
        }))
        const res = await api.storageClean(selected, { cutoffAt: preview.cutoffAt, targets })
        setResultMsg(formatCleanupResult(res, t))
        setConfirmed(false)
        const updatedPreview = await api.storagePreview(selected)
        setPreview(updatedPreview)
        onCleaned?.()
      } catch (err) {
        setPreviewError(err instanceof Error ? err.message : String(err))
      } finally {
        setRunning(false)
      }
    }

    const canExecute = confirmed && !running && !loadingPreview && preview && preview.affectedRows > 0

    const body = h('div', { className: 'tl-storage-body' },
      h('p', { className: 'tl-storage-desc' }, tr(t, 'storageDesc', { agentId: agentId || 'dsh' })),
      h('div', { className: 'tl-storage-options', role: 'radiogroup', 'aria-label': tr(t, 'storageTitle') },
        ACTIONS.map((act) => h('label', {
          key: act.id,
          className: selected === act.id ? 'tl-storage-opt is-selected' : 'tl-storage-opt',
        },
        h('input', {
          type: 'radio',
          name: 'tl-storage-action',
          value: act.id,
          checked: selected === act.id,
          onChange: () => {
            setSelected(act.id)
            setResultMsg(null)
          },
        }),
        h('span', { className: act.danger ? 'tl-storage-opt-label is-danger' : 'tl-storage-opt-label' }, tr(t, act.labelKey)),
        )),
      ),

      h('div', { className: 'tl-storage-preview' },
        loadingPreview
          ? h('div', { className: 'tl-detail-state' }, tr(t, 'storagePreviewLoading'))
          : previewError
            ? h('div', { className: 'tl-detail-state tl-detail-state--error' }, previewError)
            : preview
              ? preview.affectedRows === 0
                ? h('div', { className: 'tl-detail-state' }, tr(t, 'storageNothing'))
                : h(React.Fragment, null,
                    h('div', { className: 'tl-storage-stats' },
                      h('span', null, tr(t, 'storagePreviewRows', { count: formatInt(preview.affectedRows) })),
                      h('span', null, tr(t, 'storagePreviewBytes', { bytes: formatBytes(preview.estimatedReclaimBytes) })),
                      h('span', null, tr(t, 'storagePreviewDbs', { count: preview.affectedDbs.length })),
                    ),
                    h('p', { className: 'tl-storage-note' },
                      h('strong', null, tr(t, 'storagePreviewKept')),
                      tr(t, preview.isTrim ? 'storagePreviewKeptTrim' : 'storagePreviewKeptDelete', {
                        other: formatInt(preview.otherAgentRows || 0),
                      }),
                    ),
                    h('p', { className: 'tl-storage-warn' }, tr(t, 'storagePreviewIrreversible')),
                  )
              : null,
      ),

      resultMsg
        ? h('div', {
            className: resultMsg.tone === 'warn' ? 'tl-storage-done tl-storage-done--warn' : 'tl-storage-done',
            role: 'status',
          }, resultMsg.text)
        : null,

      preview && preview.affectedRows > 0
        ? h('label', { className: 'tl-confirm-check' },
            h('input', {
              type: 'checkbox',
              checked: confirmed,
              onChange: (event) => setConfirmed(event.target.checked),
            }),
            h('span', null, tr(t, 'storageConfirmCheck')),
          )
        : null,
    )

    const footer = h('div', { className: 'tl-modal-footer' },
      renderBtn({ variant: 'outline', onClick: onClose, disabled: running }, tr(t, 'close')),
      renderBtn({
        variant: 'primary',
        className: 'tl-btn-danger',
        disabled: !canExecute,
        onClick: handleExecute,
      }, tr(t, running ? 'storageRunning' : 'storageConfirmBtn')),
    )

    if (isReactComponent(Modal)) {
      return h(Modal, {
        open,
        onClose,
        title: tr(t, 'storageTitle'),
        tone: 'warning',
        closeLabel: tr(t, 'close'),
        footer,
      }, body)
    }
    return h('div', { className: 'tl-drawer-root' },
      h('div', { className: 'tl-drawer-mask', onClick: onClose }),
      h('div', { className: 'tl-fallback-modal', role: 'dialog', 'aria-modal': 'true', 'aria-label': tr(t, 'storageTitle') },
        h('div', { className: 'tl-drawer-head' }, h('h3', { className: 'tl-drawer-title' }, tr(t, 'storageTitle'))),
        body,
        footer,
      ),
    )
  }
}
