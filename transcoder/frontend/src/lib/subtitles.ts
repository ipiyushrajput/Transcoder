/** Live subtitle rendition (backend/live_subtitles.py) and what viewers get with the captions. */
import type { CaptionsForm } from './captions'

export interface SubtitlesForm {
  mode: 'off' | 'input' | 'captions'
  language: string
  name: string
  channel: string
  default: boolean
}

export interface InputTracks {
  subtitles: { language: string | null; name: string | null; default: boolean }[]
  captions: { language: string | null; name: string | null; channel: string | null }[]
}

export const SUBTITLE_DEFAULTS: SubtitlesForm = { mode: 'off', language: 'en', name: '', channel: 'CC1', default: true }

export const SUBTITLE_SOURCES = [
  { value: 'input', label: "Input's subtitle track" },
  { value: 'captions', label: 'Converted from closed captions' },
]

export type ViewersGet = 'cc' | 'subtitles' | 'both' | 'none'
export const VIEWERS_GET = [
  { value: 'cc', label: 'Closed captions' },
  { value: 'subtitles', label: 'Subtitle track' },
  { value: 'both', label: 'Both' },
  { value: 'none', label: 'None' },
]

export function viewersGet(cc: CaptionsForm, sub: SubtitlesForm): ViewersGet {
  if (sub.mode === 'off') return cc.mode === 'off' ? 'none' : 'cc'
  return cc.mode === 'off' ? 'subtitles' : 'both'
}

/** Both settings after choosing `get`; what is already set is kept. */
export function chooseViewersGet(get: ViewersGet, cc: CaptionsForm, sub: SubtitlesForm, tracks?: InputTracks | null): [CaptionsForm, SubtitlesForm] {
  const withCc = get === 'cc' || get === 'both'
  const withSub = get === 'subtitles' || get === 'both'
  const nextCc: CaptionsForm = withCc ? (cc.mode === 'off' ? { ...cc, mode: 'auto' } : cc) : { ...cc, mode: 'off' }
  if (!withSub) return [nextCc, { ...sub, mode: 'off' }]
  if (sub.mode !== 'off') return [nextCc, sub]
  const found = tracks?.subtitles.find((t) => t.default) ?? tracks?.subtitles[0]
  // Validated, and no subtitle track in there: captions are the only source left.
  const mode = tracks && !found ? 'captions' : 'input'
  return [nextCc, { ...sub, mode, language: found?.language || sub.language, name: found?.name || sub.name }]
}

export function subtitlesFrom(raw: unknown): SubtitlesForm {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>
  const s = (v: unknown, d: string) => (typeof v === 'string' && v ? v : d)
  return {
    mode: ['input', 'captions'].includes(r.mode as string) ? (r.mode as SubtitlesForm['mode']) : 'off',
    language: s(r.language, 'en'), name: s(r.name, ''), channel: s(r.channel, 'CC1'), default: r.default !== false,
  }
}

export function subtitlesProblem(s: SubtitlesForm, inputUrl: string, inputType: string, tracks?: InputTracks | null): string {
  if (s.mode === 'off') return ''
  if (!/^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?$/.test(s.language)) return 'Subtitle language must be a code such as en or es'
  if (/["\r\n]/.test(s.name) || s.name.length > 40) return 'Subtitle name: 40 characters at most, no quotes'
  if (s.mode === 'input') {
    const hls = inputType === 'HLS' || /\.m3u8(\?|$)/i.test(inputUrl)
    if (!hls) return "Only an HLS input has a subtitle track. Choose 'Converted from closed captions'"
    if (tracks && !tracks.subtitles.length) return "This input lists no subtitle track. Choose 'Converted from closed captions'"
  }
  return ''
}
