/** Live embedded-caption settings (backend/live_captions.py). */
export interface CaptionsForm {
  mode: 'auto' | 'passthrough' | 'off'
  channel: string
  language: string
  name: string
}

export const CAPTION_DEFAULTS: CaptionsForm = { mode: 'auto', channel: 'CC1', language: 'en', name: '' }

export const CAPTION_MODES = [
  { value: 'auto', label: 'Auto (pass through when found)' },
  { value: 'passthrough', label: 'Pass through' },
  { value: 'off', label: 'Remove' },
]

export const CAPTION_CHANNELS = ['CC1', 'CC2', 'CC3', 'CC4', 'SERVICE1', 'SERVICE2'].map((c) => ({ value: c, label: c }))

export function captionsFrom(raw: unknown): CaptionsForm {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>
  const mode = ['auto', 'passthrough', 'off'].includes(r.mode as string) ? (r.mode as CaptionsForm['mode']) : 'auto'
  const s = (v: unknown, d: string) => (typeof v === 'string' && v ? v : d)
  return { mode, channel: s(r.channel, 'CC1'), language: s(r.language, 'en'), name: s(r.name, '') }
}

export function captionsProblem(c: CaptionsForm): string {
  if (c.mode === 'off') return ''
  if (!/^(CC[1-4]|SERVICE([1-9]|[1-5][0-9]|6[0-3]))$/.test(c.channel)) return 'Caption channel must be CC1 to CC4 or SERVICE1 to SERVICE63'
  if (!/^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?$/.test(c.language)) return 'Caption language must be a code such as en or es'
  if (!/^[A-Za-z0-9 ._()-]{0,40}$/.test(c.name)) return 'Caption name: letters, digits, spaces and . _ ( ) - (40 max)'
  return ''
}
