/** Overlays burned into the output: what the form edits and the API takes as `overlays`. */

export type OverlayKind = 'vod' | 'live'
export type OverlayOption = string | number | null

export interface OverlayType {
  key: string
  label: string
  group: 'layout' | 'graphic'
  description: string
  /** frame_window: 16:9 with a transparent video area; frame: 16:9; free: any picture. */
  art: 'frame_window' | 'frame' | 'free'
  options: Record<string, OverlayOption>
  size_range?: [number, number] | null
}

export interface Overlay {
  id: string
  type: string
  /** null = the built-in picture. */
  asset_id: string | null
  all_time: boolean
  /** VOD: seconds of the output. Live: an ISO instant. */
  start: number | string | null
  end: number | string | null
  options: Record<string, OverlayOption>
}

/** A running channel's overlay, with where it stands. */
export interface LiveOverlay extends Overlay {
  state: 'scheduled' | 'on_air' | 'ended' | 'failed'
  error?: string | null
}

export const LAYOUTS = ['lband', 'rband', 'top_band', 'bottom_band', 'pip', 'double_box']
export const CORNERS = [
  { value: 'top_right', label: 'Top right' },
  { value: 'top_left', label: 'Top left' },
  { value: 'bottom_right', label: 'Bottom right' },
  { value: 'bottom_left', label: 'Bottom left' },
]
export const LIVE_GAP_S = 15

const LABELS: Record<string, string> = {
  lband: 'L-band', rband: 'Right L', top_band: 'Top band', bottom_band: 'Bottom band', pip: 'PIP',
  double_box: 'Double box', logo: 'Logo', lower_third: 'Lower third', ticker: 'Ticker', clock: 'Clock', qr: 'QR code',
}
export const overlayLabel = (type: string) => LABELS[type] ?? type

export const newOverlayId = () => `o${Date.now().toString(36)}${Math.random().toString(36).slice(2, 7)}`

/** "90", "1:30" or "00:01:30" as seconds; null when it is not a time. */
export function parseHms(text: string): number | null {
  const t = text.trim()
  if (!/^\d{1,6}(\.\d+)?$|^\d{1,3}:\d{1,2}(\.\d+)?$|^\d{1,3}:\d{1,2}:\d{1,2}(\.\d+)?$/.test(t)) return null
  const parts = t.split(':').map(Number)
  if (parts.length > 1 && parts.slice(1).some((p) => p >= 60)) return null
  return parts.reduce((sum, p) => sum * 60 + p, 0)
}

export function formatHms(seconds: number): string {
  const whole = Math.floor(Math.max(0, seconds) + 1e-6)
  const part = Math.round((Math.max(0, seconds) - whole) * 100) / 100
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(Math.floor(whole / 3600))}:${p(Math.floor(whole / 60) % 60)}:${p(whole % 60)}${part >= 0.01 ? String(part).slice(1) : ''}`
}

/** A date as the value of a datetime-local field, in the browser's time zone. */
export function toLocalField(d: Date): string {
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

const timecode = (tc: string, fps: number): number | null => {
  const m = /^(\d{2}):(\d{2}):(\d{2})[:;](\d{2})$/.exec(tc.trim())
  return m ? +m[1] * 3600 + +m[2] * 60 + +m[3] + +m[4] / (fps || 25) : null
}

/** How long the VOD output is: the clips together, or the whole input. */
export function outputLength(
  duration: number | undefined, clips: { start_timecode: string; end_timecode: string }[], fps: number,
): number | null {
  if (!clips.length) return duration && duration > 0 ? duration : null
  let sum = 0
  for (const c of clips) {
    const a = timecode(c.start_timecode, fps), b = timecode(c.end_timecode, fps)
    if (a === null || b === null || b <= a) return null
    sum += b - a
  }
  return sum
}

/** The overlay's window as numbers (seconds, or epoch seconds for live). */
export function overlayWindow(o: Overlay, kind: OverlayKind): [number, number] {
  if (o.all_time) return [-Infinity, Infinity]
  const n = (v: number | string | null) => (kind === 'live' ? Date.parse(String(v)) / 1000 : Number(v))
  return [n(o.start), n(o.end)]
}

const lane = (t: string) => (LAYOUTS.includes(t) ? 'layout' : t === 'ticker' || t === 'clock' ? t : 'image')

/** Why this overlay cannot be applied next to the others, or ''. Mirrors backend/overlays.py. */
export function overlayProblem(
  o: Overlay, others: Overlay[], kind: OverlayKind, length: number | null, now = Date.now() / 1000,
): string {
  const [s, e] = overlayWindow(o, kind)
  if (Number.isNaN(s) || Number.isNaN(e)) return 'Set a start and an end time, or tick All time'
  if (e <= s) return 'The end must be after the start'
  if (e - s < 2) return 'It must stay on screen for at least 2 seconds'
  if (kind === 'live' && e <= now) return 'The end time has already passed'
  if (kind === 'vod' && !o.all_time && length !== null && e > length + 0.05) {
    return `The video ends at ${formatHms(length)}. Choose an earlier end time`
  }
  const text = (k: string) => String(o.options[k] ?? '').trim()
  if (o.type === 'lower_third' && !text('title')) return 'Enter the headline'
  if (o.type === 'ticker' && !text('text')) return 'Enter the ticker text'
  if (o.type === 'qr' && !o.asset_id && !/^https?:\/\/\S+$/.test(text('url'))) return 'Enter the link for the QR code, or add an image'
  if (o.type === 'clock' && o.options.mode === 'countdown' && kind === 'live' && !text('target')) return 'Choose the time to count down to'
  const gap = kind === 'live' ? LIVE_GAP_S : 0
  const mine = lane(o.type)
  const same = others.filter((x) => x.id !== o.id && lane(x.type) === mine).map((x) => ({ x, w: overlayWindow(x, kind) }))
  if (mine !== 'image') {
    const hit = same.find(({ w }) => s < w[1] + gap && w[0] < e + gap)
    if (hit) {
      const what = mine === 'layout' ? 'Only one overlay can resize the video at a time' : `Only one ${mine} can show at a time`
      const apart = gap && !(s < hit.w[1] && hit.w[0] < e) ? `. Leave ${gap} s between them` : ''
      return `${what}: this one meets the ${overlayLabel(hit.x.type)}${apart}`
    }
  } else if (same.filter(({ w }) => s < w[1] + gap && w[0] < e + gap).length >= 4) {
    return 'At most 4 logos, QR codes and lower thirds can show at a time'
  }
  return ''
}

/** "All time", "00:00:05 to 00:00:20" or the local clock times. */
export function describeWindow(o: Overlay, kind: OverlayKind): string {
  if (o.all_time) return 'All time'
  if (kind === 'vod') return `${formatHms(Number(o.start))} to ${formatHms(Number(o.end))}`
  const a = new Date(String(o.start)), b = new Date(String(o.end))
  const t = (d: Date) => d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
  const day = (d: Date) => d.toLocaleDateString([], { month: 'short', day: 'numeric' })
  return a.toDateString() === b.toDateString() ? `${day(a)}, ${t(a)} to ${t(b)}` : `${day(a)}, ${t(a)} to ${day(b)}, ${t(b)}`
}

/** The stored list for the form; anything unreadable is left out. */
export function overlaysFrom(raw: unknown): Overlay[] {
  if (!Array.isArray(raw)) return []
  return raw.filter((o) => o && typeof o === 'object' && typeof o.type === 'string' && LABELS[o.type]).map((o) => ({
    id: String(o.id || newOverlayId()), type: o.type, asset_id: o.asset_id ?? null, all_time: !!o.all_time,
    start: o.start ?? null, end: o.end ?? null, options: { ...(o.options ?? {}) },
  }))
}

/** Where the art and the video go, for the little diagram beside the dropdown (percent). */
type Box = [x: number, y: number, w: number, h: number]
export const DIAGRAM: Record<string, { video: Box; art?: Box[]; behind?: boolean }> = {
  lband: { video: [24, 0, 76, 72], behind: true },
  rband: { video: [0, 0, 76, 72], behind: true },
  top_band: { video: [0, 14, 100, 86], behind: true },
  bottom_band: { video: [0, 0, 100, 78], behind: true },
  pip: { video: [53, 29, 43, 43], behind: true },
  double_box: { video: [3, 19, 61, 61], behind: true },
  logo: { video: [0, 0, 100, 100], art: [[76, 7, 19, 14]] },
  lower_third: { video: [0, 0, 100, 100], art: [[5, 71, 46, 20]] },
  ticker: { video: [0, 0, 100, 100], art: [[0, 90, 100, 10]] },
  clock: { video: [0, 0, 100, 100], art: [[5, 7, 20, 12]] },
  qr: { video: [0, 0, 100, 100], art: [[80, 62, 16, 30]] },
}
