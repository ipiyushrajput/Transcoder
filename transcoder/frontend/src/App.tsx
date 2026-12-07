/**
 * Application shell — the StreamLens layout.
 *
 * A fixed dark rail on the left (VOD, Live, Jobs, the collapse arrow and the health pill)
 * and the page to its right. Each section is a real URL under the base path
 * (/transcoder/vod, /transcoder/live, /transcoder/jobs), so links, reloads and the browser's
 * back button all work. Pages stay mounted and are hidden with CSS rather than unmounted, so
 * a half-filled form survives a look at the Jobs list; server data is refetched whenever a
 * page is navigated to.
 */

import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useState } from 'react'
import { Navigate, useLocation, useNavigate } from 'react-router-dom'
import { api } from './api/client'
import type { LivePrefill, VodPrefill } from './api/types'
import { NAV, Sidebar, useRailCollapsed, type TabId } from './components/layout/Sidebar'
import { JobsPage, type OpenInForm } from './pages/JobsPage'
import { LivePage } from './pages/LivePage'
import { VodPage } from './pages/VodPage'

const HOUR = 3_600_000

const DEGRADED_NOTE: Record<string, string> = {
  ffmpeg: 'FFmpeg is not available, so jobs cannot run.',
  ffprobe: 'ffprobe is not available, so inputs cannot be analysed.',
  database: 'The database does not answer, so jobs are not saved.',
  schema: 'The database is behind this build.',
  disk: 'The work volume is nearly full; new jobs are refused.',
}

export function tabFromPath(pathname: string): TabId | null {
  const first = pathname.replace(/^\/+/, '').split('/')[0]
  return (NAV.find((n) => n.id === first)?.id ?? null) as TabId | null
}

export default function App() {
  const location = useLocation()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [collapsed, setCollapsed] = useRailCollapsed()
  const tab = tabFromPath(location.pathname)

  // Clone/Edit from Jobs travels as state; the token lets the same job be sent twice.
  const [vodPrefill, setVodPrefill] = useState<{ data: VodPrefill; token: number } | null>(null)
  const [livePrefill, setLivePrefill] = useState<{ data: LivePrefill; token: number } | null>(null)

  const health = useQuery({
    queryKey: ['health'],
    queryFn: api.health,
    refetchInterval: HOUR,
    refetchOnWindowFocus: true,
  })

  // Fresh data on every navigation: whatever the user did elsewhere is reflected here.
  useEffect(() => {
    void queryClient.invalidateQueries({ queryKey: ['health'] })
    if (tab === 'jobs') void queryClient.invalidateQueries({ queryKey: ['jobs'] })
  }, [tab, location.key, queryClient])

  const go = useCallback((id: TabId) => navigate(`/${id}`), [navigate])

  const openInForm = useCallback(
    (target: OpenInForm) => {
      if (target.type === 'VOD') {
        setVodPrefill((cur) => ({ data: target.data, token: (cur?.token ?? 0) + 1 }))
        navigate('/vod')
      } else {
        setLivePrefill((cur) => ({ data: target.data, token: (cur?.token ?? 0) + 1 }))
        navigate('/live')
      }
    },
    [navigate],
  )

  if (!tab) return <Navigate to="/jobs" replace />

  const degraded = health.data?.degraded ?? []
  const checks = health.data?.checks ?? {}
  const railHealth = health.isError
    ? { ok: false, label: 'Offline', detail: 'The Transcoder API cannot be reached.' }
    : {
        ok: degraded.length === 0,
        label: degraded.length === 0 ? (health.data ? `${health.data.env} · healthy` : 'Checking…') : 'Degraded',
        detail: degraded
          .map((item) => (checks[item]?.detail as string | undefined) || DEGRADED_NOTE[item] || `${item} is unavailable.`)
          .join(' '),
      }

  return (
    <div className="min-h-full">
      <Sidebar
        active={tab}
        onSelect={go}
        collapsed={collapsed}
        onToggle={() => setCollapsed(!collapsed)}
        health={railHealth}
      />
      <main
        className="min-h-screen transition-[margin] duration-150"
        style={{ marginLeft: collapsed ? 72 : 232 }}
      >
        <div className={tab === 'vod' ? '' : 'panel-hidden'}>
          <VodPage prefill={vodPrefill} onOpenJobs={() => go('jobs')} />
        </div>
        <div className={tab === 'live' ? '' : 'panel-hidden'}>
          <LivePage prefill={livePrefill} onOpenJobs={() => go('jobs')} />
        </div>
        <div className={tab === 'jobs' ? '' : 'panel-hidden'}>
          <JobsPage active={tab === 'jobs'} onOpenInForm={openInForm} />
        </div>
      </main>
    </div>
  )
}
