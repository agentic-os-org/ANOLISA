/**
 * DSH Web UI client plugin entry for `@anolisa/dsh-tokenless`.
 *
 * Registers localized copy, the `main` keyed panel (`tokenless`), and the
 * `sidebar.panellist` navigation entry using DSH's native slot protocol.
 */
import { createTokenlessApi } from './api.js'
import { createDashboard } from './Dashboard.js'
import { createIcons } from './icons.js'
import { LOCALE_NS, locales } from './locales.js'

const PANEL_ID = 'tokenless'

export function createClientPlugin(requireModule) {
  const React = requireModule('react')
  const ReactDOM = requireModule('react-dom')
  const primitives = requireModule('@deepseek-ai/dsh-client-ui-primitives') || {}
  const icons = createIcons(React)
  const Dashboard = createDashboard(React, ReactDOM, icons, primitives)

  return {
    inject: ['slots', 'locale', 'connection'],
    apply(ctx) {
      ctx.effect(() => ctx.locale.register(LOCALE_NS, locales), 'tokenless: dictionaries')
      const bindT = typeof ctx.locale.bind === 'function' ? ctx.locale.bind(LOCALE_NS) : (key) => locales.zh[key] || key
      const api = createTokenlessApi(ctx.connection)

      function getSessionTitles() {
        const titles = {}
        try {
          const snap = ctx.get?.('sessions')?.list?.getSnapshot?.()
          if (snap?.byId && typeof snap.byId === 'object') {
            for (const [id, item] of Object.entries(snap.byId)) {
              const label = item?.displayTitle || item?.title
              if (typeof label === 'string' && label.trim().length > 0) titles[id] = label.trim()
            }
          }
        } catch {
          // Optional host session store unavailable.
        }
        return titles
      }

      function canOpenSession(sessionId) {
        try {
          const uiWorkspace = ctx.get?.('uiWorkspace')
          const sessions = ctx.get?.('sessions')?.list?.getSnapshot?.()
          const workspaces = ctx.get?.('workspaces')?.list?.getSnapshot?.()
          if (typeof uiWorkspace?.openSession !== 'function' || !sessions || !workspaces) return false
          if (workspaces.state === 'error' || sessions.phase === 'pending' || workspaces.phase === 'pending') return false
          if (Array.isArray(workspaces.archivedSessionIds) && workspaces.archivedSessionIds.includes(sessionId)) return false
          return Array.isArray(sessions.ids) && sessions.ids.includes(sessionId)
        } catch {
          return false
        }
      }

      function onOpenSession(sessionId) {
        if (!canOpenSession(sessionId)) return
        ctx.get?.('uiWorkspace')?.openSession?.(sessionId)
      }

      function subscribeReset(listener) {
        if (typeof ctx.on !== 'function') return () => {}
        return ctx.on('connection/reset', listener)
      }

      function subscribeStores(listener) {
        const unsubs = []
        for (const serviceName of ['sessions', 'workspaces']) {
          try {
            const sub = ctx.get?.(serviceName)?.list?.subscribe
            if (typeof sub === 'function') {
              const off = sub(listener)
              if (typeof off === 'function') unsubs.push(off)
            }
          } catch {
            // Optional store absent.
          }
        }
        return () => {
          for (const off of unsubs) {
            try { off() } catch {}
          }
        }
      }

      ctx.slots.inject('main', () => ctx.slots.register({
        name: 'main',
        key: PANEL_ID,
        locale: LOCALE_NS,
        inject: () => ({
          api,
          subscribeReset,
          subscribeStores,
          getSessionTitles,
          canOpenSession,
          onOpenSession,
        }),
      }, Dashboard))

      ctx.slots.inject('sidebar.panellist', () => ctx.slots.register({
        name: 'sidebar.panellist',
        id: PANEL_ID,
        order: 20,
        locale: LOCALE_NS,
        label: () => bindT('panel'),
      }, icons.TokenlessIcon))
    },
  }
}
