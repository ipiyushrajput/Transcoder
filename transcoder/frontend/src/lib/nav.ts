/**
 * Every section is its own page: links are real page loads, so the login is checked and each
 * page fetches its data fresh on every visit. Clone and Edit travel in the URL.
 */

export type TabId = 'jobs' | 'vod' | 'live'

const BASE = (import.meta.env.BASE_URL || '/').replace(/\/+$/, '')

export function pageUrl(tab: TabId, params?: Record<string, string | undefined>): string {
  const q = new URLSearchParams()
  for (const [k, v] of Object.entries(params ?? {})) if (v) q.set(k, v)
  const qs = q.toString()
  return `${BASE}/${tab}${qs ? `?${qs}` : ''}`
}

/** Full page load (never client-side routing). */
export function goTo(tab: TabId, params?: Record<string, string | undefined>): void {
  window.location.assign(pageUrl(tab, params))
}

/** The section a path (below the base path, or including it) names; null for anything else. */
export function tabFromPath(pathname: string): TabId | null {
  const rest = pathname.startsWith(BASE + '/') ? pathname.slice(BASE.length) : pathname
  const first = rest.replace(/^\/+/, '').split('/')[0]
  return first === 'jobs' || first === 'vod' || first === 'live' ? first : null
}

/** ?clone=<id> / ?edit=<id> / ?new=<id> from a query string. */
export function readParam(search: string, name: 'clone' | 'edit' | 'new'): string | null {
  const v = new URLSearchParams(search).get(name)
  return v && /^[\w-]{1,64}$/.test(v) ? v : null
}

/** The tab of the Jobs page that ?type=vod / ?type=live names (VOD when absent). */
export function jobTypeParam(search: string): 'VOD' | 'LIVE' {
  return new URLSearchParams(search).get('type')?.toLowerCase() === 'live' ? 'LIVE' : 'VOD'
}

/** Set once a form has been saved and the page is navigating away on purpose. */
let leaving = false

/** Ask before leaving a page whose form holds unsaved input (the browser's own prompt). */
export function guardUnsaved(dirty: boolean): () => void {
  const onBeforeUnload = (e: BeforeUnloadEvent) => {
    if (!dirty || leaving) return
    e.preventDefault()
    e.returnValue = ''
  }
  window.addEventListener('beforeunload', onBeforeUnload)
  return () => window.removeEventListener('beforeunload', onBeforeUnload)
}

/** Leave a form page for its tab in Jobs without the unsaved-input prompt (the job was just saved). */
export function leaveForJobs(type: 'vod' | 'live', newJobId?: string): void {
  // The listener added by guardUnsaved still holds the old "dirty" value: this flag tells it
  // the input was saved, so no "Leave site?" prompt appears after a job was created.
  leaving = true
  goTo('jobs', { type, new: newJobId })
}
