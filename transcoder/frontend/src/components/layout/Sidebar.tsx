/**
 * The navigation rail, as in StreamLens. Each entry is a real link: choosing a section loads
 * that page afresh. The collapse choice is remembered per browser; below 1024 px the rail
 * shows icons only. The dot at the bottom is the service health.
 */

import { useEffect, useState } from 'react'
import { pageUrl, type TabId } from '../../lib/nav'
import { cx } from '../ui'
import { BrandMark, IconCollapse, IconExpand, IconJobs, IconLive, IconVod } from '../ui/icons'

export type { TabId }

export const NAV: { id: TabId; label: string; Icon: (p: { size?: number }) => JSX.Element }[] = [
  { id: 'jobs', label: 'Jobs', Icon: IconJobs },
  { id: 'vod', label: 'VOD', Icon: IconVod },
  { id: 'live', label: 'Live', Icon: IconLive },
]

export const RAIL_STORAGE_KEY = 'transcoder.rail.collapsed'

/** Below this width the rail always shows icons only, whatever the stored preference is. */
const NARROW = '(max-width: 1023px)'

export function readRailPreference(storage: Pick<Storage, 'getItem'> | undefined): boolean {
  try {
    return storage?.getItem(RAIL_STORAGE_KEY) === '1'
  } catch {
    return false
  }
}

export function useRailCollapsed(): [boolean, (value: boolean) => void] {
  const [collapsed, setCollapsed] = useState(() => readRailPreference(window.localStorage))
  const [narrow, setNarrow] = useState(() => window.matchMedia(NARROW).matches)

  useEffect(() => {
    try {
      window.localStorage.setItem(RAIL_STORAGE_KEY, collapsed ? '1' : '0')
    } catch {
      /* a browser that refuses storage still renders; the choice just is not remembered */
    }
  }, [collapsed])

  useEffect(() => {
    const query = window.matchMedia(NARROW)
    const onChange = (event: MediaQueryListEvent) => setNarrow(event.matches)
    query.addEventListener('change', onChange)
    return () => query.removeEventListener('change', onChange)
  }, [])

  return [collapsed || narrow, setCollapsed]
}

export function Sidebar({
  active,
  collapsed,
  onToggle,
  health,
}: {
  active: TabId
  collapsed: boolean
  onToggle: () => void
  health: { ok: boolean; label: string; detail: string }
}) {
  return (
    <nav
      aria-label="Sections"
      className={cx(
        'fixed inset-y-0 left-0 z-30 flex flex-col bg-rail text-rail-text transition-[width] duration-150',
        collapsed ? 'w-[72px]' : 'w-[232px]',
      )}
    >
      <div className={cx('flex items-center gap-3 px-4 py-5', collapsed && 'justify-center px-0')}>
        <BrandMark size={collapsed ? 32 : 34} />
        {!collapsed && (
          <div className="min-w-0">
            <p className="truncate text-[15px] font-semibold leading-tight tracking-tight">
              Transcoder
            </p>
            <p className="truncate text-[10px] font-semibold uppercase tracking-[0.14em] text-rail-muted">
              Samsung TV Plus
            </p>
          </div>
        )}
      </div>

      <ul className="mt-2 flex-1 space-y-0.5 px-2">
        {NAV.map(({ id, label, Icon }) => {
          const isActive = id === active
          return (
            <li key={id}>
              <a
                href={pageUrl(id)}
                aria-current={isActive ? 'page' : undefined}
                title={collapsed ? label : undefined}
                className={cx(
                  'relative flex w-full items-center gap-3 rounded-tile py-2.5 text-small font-semibold transition-colors duration-150',
                  collapsed ? 'justify-center px-0' : 'px-3',
                  isActive
                    ? 'bg-rail-active text-white'
                    : 'text-rail-muted hover:bg-rail-hover hover:text-rail-text',
                )}
              >
                {isActive && (
                  <span className="absolute inset-y-1 left-0 w-[3px] rounded-pill bg-pink-500" />
                )}
                <Icon size={18} />
                {!collapsed && <span className="truncate">{label}</span>}
              </a>
            </li>
          )
        })}
      </ul>

      <div className={cx('flex items-center gap-2 border-t border-rail-border py-3', collapsed ? 'flex-col px-2' : 'px-4')}>
        <span
          role="status"
          title={health.ok ? 'All systems normal' : health.detail || health.label}
          aria-label={health.ok ? 'Healthy' : health.label}
          className="flex min-w-0 flex-1 items-center gap-2"
        >
          <span
            className={cx(
              'inline-block h-2.5 w-2.5 shrink-0 rounded-full',
              health.ok ? 'bg-clean-500' : 'bg-pink-500',
            )}
          />
          {!collapsed && !health.ok && (
            <span className="truncate text-[11px] font-semibold text-pink-300">{health.label}</span>
          )}
        </span>
        <button
          type="button"
          onClick={onToggle}
          aria-label={collapsed ? 'Expand the navigation rail' : 'Collapse the navigation rail'}
          title={collapsed ? 'Expand' : 'Collapse'}
          className="rounded-tile p-1.5 text-rail-muted transition-colors duration-150 hover:bg-rail-hover hover:text-rail-text"
        >
          {collapsed ? <IconExpand size={18} /> : <IconCollapse size={18} />}
        </button>
      </div>
    </nav>
  )
}
