/**
 * Every section is its own page: links are real page loads, so the login is checked and each
 * page fetches its data fresh on every visit. Clone and Edit travel in the URL.
 */

/** Each section is a table of its jobs (/vod, /live) with the form that adds one (/vod/new, /live/new). */
export type TabId = 'vod' | 'live'
export interface Page {
  tab: TabId
  form: boolean
}

const BASE = (import.meta.env.BASE_URL || '/').replace(/\/+$/, '')

function address({ tab, form }: Page, query: URLSearchParams): string {
  const qs = query.toString()
  return `${BASE}/${tab}${form ? '/new' : ''}${qs ? `?${qs}` : ''}`
}

const queryOf = (params?: Record<string, string | undefined>) =>
  new URLSearchParams(Object.entries(params ?? {}).filter((e): e is [string, string] => !!e[1]))

/** A section's table. */
export const pageUrl = (tab: TabId, params?: Record<string, string | undefined>) => address({ tab, form: false }, queryOf(params))

/** A section's form: empty, or filled in from a job (clone, edit). */
export const formUrl = (tab: TabId, params?: Record<string, string | undefined>) => address({ tab, form: true }, queryOf(params))

/** Full page load (never client-side routing). */
export function goTo(url: string): void {
  window.location.assign(url)
}

/** The page an address names, or the address to go to instead: the first section, and the
 * links of before the Jobs page became the two tables (/jobs?type=live, /live?edit=<id>). */
export function resolvePage(pathname: string, search = ''): Page | string {
  const rest = pathname.startsWith(BASE + '/') ? pathname.slice(BASE.length) : pathname
  const [first, second] = rest.replace(/^\/+/, '').split('/')
  const query = new URLSearchParams(search)
  if (first === 'vod' || first === 'live') {
    const form = second === 'new'
    return !form && (query.has('clone') || query.has('edit')) ? address({ tab: first, form: true }, query) : { tab: first, form }
  }
  const tab = first === 'jobs' && query.get('type')?.toLowerCase() === 'live' ? 'live' : 'vod'
  query.delete('type')
  return address({ tab, form: false }, first === 'jobs' ? query : new URLSearchParams())
}

/** ?clone=<id> / ?edit=<id> / ?new=<id> from a query string. */
export function readParam(search: string, name: 'clone' | 'edit' | 'new'): string | null {
  const v = new URLSearchParams(search).get(name)
  return v && /^[\w-]{1,64}$/.test(v) ? v : null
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

/** Leave a form page for its table without the unsaved-input prompt (the job was just saved). */
export function leaveForJobs(tab: TabId, newJobId?: string): void {
  // The listener added by guardUnsaved still holds the old "dirty" value: this flag tells it
  // the input was saved, so no "Leave site?" prompt appears after a job was created.
  leaving = true
  goTo(pageUrl(tab, { new: newJobId }))
}
