/** Crisp inline SVG icons (no external icon package required). */
export function createIcons(React) {
  const h = React.createElement

  function svg(size, children, extra = {}) {
    return h('svg', {
      width: size,
      height: size,
      viewBox: '0 0 16 16',
      fill: 'none',
      xmlns: 'http://www.w3.org/2000/svg',
      'aria-hidden': 'true',
      ...extra,
    }, children)
  }

  return {
    // Returns the SVG directly as required by DSH's `sidebar.panellist` slot.
    TokenlessIcon({ size = 16, className } = {}) {
      return svg(size, [
        h('rect', { key: 'r1', x: 2, y: 2.5, width: 12, height: 11, rx: 2.5, stroke: 'currentColor', strokeWidth: 1.35 }),
        h('path', { key: 'p1', d: 'M5.25 6.25L8 8.75L10.75 6.25', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round', strokeLinejoin: 'round' }),
        h('path', { key: 'p2', d: 'M5.25 10.5H10.75', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round' }),
      ], { className })
    },
    RefreshIcon({ size = 15 } = {}) {
      return svg(size, [
        h('path', { key: 'p1', d: 'M13 8A5 5 0 1 1 11.54 4.46L13 5.9', stroke: 'currentColor', strokeWidth: 1.4, strokeLinecap: 'round', strokeLinejoin: 'round' }),
        h('path', { key: 'p2', d: 'M13 2.75V5.9H9.85', stroke: 'currentColor', strokeWidth: 1.4, strokeLinecap: 'round', strokeLinejoin: 'round' }),
      ])
    },
    MoreIcon({ size = 15 } = {}) {
      return svg(size, [
        h('circle', { key: 'c1', cx: 3.5, cy: 8, r: 1.2, fill: 'currentColor' }),
        h('circle', { key: 'c2', cx: 8, cy: 8, r: 1.2, fill: 'currentColor' }),
        h('circle', { key: 'c3', cx: 12.5, cy: 8, r: 1.2, fill: 'currentColor' }),
      ])
    },
    ChevronDownIcon({ size = 14 } = {}) {
      return svg(size, h('path', { d: 'M4 6L8 10L12 6', stroke: 'currentColor', strokeWidth: 1.4, strokeLinecap: 'round', strokeLinejoin: 'round' }))
    },
    ChevronRightIcon({ size = 13 } = {}) {
      return svg(size, h('path', { d: 'M6 3.5L10.5 8L6 12.5', stroke: 'currentColor', strokeWidth: 1.4, strokeLinecap: 'round', strokeLinejoin: 'round' }))
    },
    SearchIcon({ size = 14 } = {}) {
      return svg(size, [
        h('circle', { key: 'c', cx: 7.25, cy: 7.25, r: 4.5, stroke: 'currentColor', strokeWidth: 1.35 }),
        h('path', { key: 'p', d: 'M10.75 10.75L13.5 13.5', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round' }),
      ])
    },
    CloseIcon({ size = 14 } = {}) {
      return svg(size, h('path', { d: 'M4 4L12 12M12 4L4 12', stroke: 'currentColor', strokeWidth: 1.4, strokeLinecap: 'round' }))
    },
    CopyIcon({ size = 13 } = {}) {
      return svg(size, [
        h('rect', { key: 'r1', x: 5.5, y: 5.5, width: 7.5, height: 7.5, rx: 1.5, stroke: 'currentColor', strokeWidth: 1.3 }),
        h('path', { key: 'p1', d: 'M3.5 10.5H3A1 1 0 0 1 2 9.5V3A1 1 0 0 1 3 2H9.5A1 1 0 0 1 10.5 3V3.5', stroke: 'currentColor', strokeWidth: 1.3, strokeLinecap: 'round' }),
      ])
    },
    CheckIcon({ size = 13 } = {}) {
      return svg(size, h('path', { d: 'M3.25 8.25L6.5 11.5L12.75 4.75', stroke: 'currentColor', strokeWidth: 1.5, strokeLinecap: 'round', strokeLinejoin: 'round' }))
    },
    ExternalIcon({ size = 12 } = {}) {
      return svg(size, [
        h('path', { key: 'p1', d: 'M9.5 2.5H13.5V6.5', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round', strokeLinejoin: 'round' }),
        h('path', { key: 'p2', d: 'M13.5 2.5L7.5 8.5', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round' }),
        h('path', { key: 'p3', d: 'M12 9.5V12.5A1 1 0 0 1 11 13.5H3.5A1 1 0 0 1 2.5 12.5V5A1 1 0 0 1 3.5 4H6.5', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round' }),
      ])
    },
    ActivityIcon({ size = 14 } = {}) {
      return svg(size, h('path', { d: 'M1.75 8H4.5L6.25 3.5L9.75 12.5L11.5 8H14.25', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round', strokeLinejoin: 'round' }))
    },
    DownloadIcon({ size = 14 } = {}) {
      return svg(size, [
        h('path', { key: 'p1', d: 'M8 2.5V10.25M8 10.25L5 7.25M8 10.25L11 7.25', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round', strokeLinejoin: 'round' }),
        h('path', { key: 'p2', d: 'M2.75 12.75H13.25', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round' }),
      ])
    },
    TrashIcon({ size = 14 } = {}) {
      return svg(size, [
        h('path', { key: 'p1', d: 'M2.75 4.5H13.25', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round' }),
        h('path', { key: 'p2', d: 'M6 2.75H10', stroke: 'currentColor', strokeWidth: 1.35, strokeLinecap: 'round' }),
        h('path', { key: 'p3', d: 'M4.25 4.5L5 12.75A1 1 0 0 0 6 13.65H10A1 1 0 0 0 11 12.75L11.75 4.5', stroke: 'currentColor', strokeWidth: 1.35, strokeLinejoin: 'round' }),
      ])
    },
  }
}
