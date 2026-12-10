/**
 * Application shell: the dark rail on the left and the current page to its right.
 *
 * Jobs, VOD and Live are separate pages (/transcoder/jobs, /vod, /live). Moving between them
 * is a full page load, so each visit starts from fresh data and passes the login check.
 */

import { useQuery } from '@tanstack/react-query'
import { useEffect } from 'react'
import { api } from './api/client'
import { Sidebar, useRailCollapsed } from './components/layout/Sidebar'
import { goTo, tabFromPath } from './lib/nav'
import { JobsPage } from './pages/JobsPage'
import { LivePage } from './pages/LivePage'
import { VodPage } from './pages/VodPage'

const HOUR = 3_600_000

/** What the rail says beside a red dot. */
const DEGRADED_LABEL: Record<string, string> = {
  ffmpeg: 'FFmpeg unavailable',
  ffprobe: 'ffprobe unavailable',
  database: 'Database down',
  schema: 'Database out of date',
  disk: 'Disk nearly full',
  directories: 'Storage not writable',
  av1: 'AV1 unavailable',
}

export { tabFromPath }

export default function App() {
  const [collapsed, setCollapsed] = useRailCollapsed()
  const tab = tabFromPath(window.location.pathname)

  useEffect(() => {
    if (!tab) goTo('jobs')
  }, [tab])

  const health = useQuery({
    queryKey: ['health'],
    queryFn: api.health,
    refetchInterval: HOUR,
    refetchOnWindowFocus: false,
  })

  if (!tab) return null

  const degraded = health.data?.degraded ?? []
  const checks = health.data?.checks ?? {}
  const railHealth = health.isError
    ? { ok: false, label: 'API unreachable', detail: 'The Transcoder API cannot be reached.' }
    : {
        ok: degraded.length === 0,
        label: degraded.map((d) => DEGRADED_LABEL[d] ?? `${d} unavailable`).join(', '),
        detail: degraded
          .map((d) => (checks[d]?.detail as string | undefined) || DEGRADED_LABEL[d] || `${d} unavailable`)
          .join(' '),
      }

  return (
    <div className="min-h-full">
      <Sidebar active={tab} collapsed={collapsed} onToggle={() => setCollapsed(!collapsed)} health={railHealth} />
      <main className="min-h-screen transition-[margin] duration-150" style={{ marginLeft: collapsed ? 72 : 232 }}>
        {tab === 'jobs' && <JobsPage />}
        {tab === 'vod' && <VodPage />}
        {tab === 'live' && <LivePage />}
      </main>
    </div>
  )
}
