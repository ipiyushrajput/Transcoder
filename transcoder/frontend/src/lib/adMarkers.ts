/**
 * Live ad markers: what the form edits and what the API takes as `ad_markers`.
 * Mirrors backend/live_cues.py (DEFAULTS, problem()).
 */

export type AdInputMode = 'passthrough' | 'block'
export type AdStyle = 'cue' | 'oatcls' | 'daterange' | 'scte35' | 'splicepoint' | 'asset'
export type AdTrigger = 'splice_insert' | 'break' | 'provider_ad' | 'distributor_ad' | 'provider_po' | 'distributor_po' | 'unscheduled'

export interface AdInsertion {
  enabled: boolean
  interval: number
  duration: number
  first_offset: number
  count: number
  command: 'splice_insert' | 'time_signal'
  segmentation_type_id: number
  event_id_start: number
  unique_program_id: number
  avail_num: number
  avails_expected: number
  upid_type: number
  upid: string
  asset: Record<string, string>
}

export interface AdMarkers {
  input: AdInputMode
  output_style: 'source' | 'selected'
  triggers: AdTrigger[]
  styles: AdStyle[]
  cue_out_format: 'duration' | 'plain'
  cont_format: 'full' | 'no_scte35' | 'none'
  insertion: AdInsertion
}

export const AD_DEFAULTS: AdMarkers = {
  input: 'block',
  output_style: 'source',
  triggers: ['splice_insert', 'provider_ad', 'distributor_ad'],
  styles: ['cue', 'oatcls'],
  cue_out_format: 'duration',
  cont_format: 'full',
  insertion: {
    enabled: false,
    interval: 300,
    duration: 60,
    first_offset: 60,
    count: 0,
    command: 'splice_insert',
    segmentation_type_id: 0x34,
    event_id_start: 1,
    unique_program_id: 0,
    avail_num: 0,
    avails_expected: 0,
    upid_type: 0,
    upid: '',
    asset: {},
  },
}

export const AD_STYLE_OPTIONS: { value: AdStyle; label: string; hint: string }[] = [
  { value: 'cue', label: 'CUE-OUT / CUE-IN', hint: 'With CUE-OUT-CONT on each segment of the break' },
  { value: 'oatcls', label: 'EXT-OATCLS-SCTE35', hint: 'Base64 SCTE-35 before CUE-OUT and CUE-IN' },
  { value: 'daterange', label: 'EXT-X-DATERANGE', hint: 'SCTE35-OUT / SCTE35-IN; adds program date time' },
  { value: 'scte35', label: 'EXT-X-SCTE35', hint: 'CUE="…" with CUE-OUT / CUE-IN' },
  { value: 'splicepoint', label: 'EXT-X-SPLICEPOINT-SCTE35', hint: 'time_signal 0x34 / 0x35' },
  { value: 'asset', label: 'EXT-X-ASSET', hint: 'Key=value metadata for the ad server' },
]

export const AD_TRIGGER_OPTIONS: { value: AdTrigger; label: string }[] = [
  { value: 'splice_insert', label: 'Splice insert' },
  { value: 'provider_ad', label: 'Provider ad (0x30/0x31)' },
  { value: 'distributor_ad', label: 'Distributor ad (0x32/0x33)' },
  { value: 'provider_po', label: 'Provider placement opportunity (0x34/0x35)' },
  { value: 'distributor_po', label: 'Distributor placement opportunity (0x36/0x37)' },
  { value: 'break', label: 'Break start / end (0x22/0x23)' },
  { value: 'unscheduled', label: 'Unscheduled event (0x40/0x41)' },
]

export const SEGMENTATION_TYPES = [
  { value: 0x30, label: '0x30 Provider ad' },
  { value: 0x32, label: '0x32 Distributor ad' },
  { value: 0x34, label: '0x34 Provider placement opportunity' },
  { value: 0x36, label: '0x36 Distributor placement opportunity' },
  { value: 0x22, label: '0x22 Break' },
]

export const UPID_TYPES = [
  { value: 0x00, label: 'None' },
  { value: 0x0c, label: 'MPU (0x0C)' },
  { value: 0x0f, label: 'URI (0x0F)' },
  { value: 0x09, label: 'ADI (0x09)' },
  { value: 0x08, label: 'TI (0x08)' },
]

const num = (v: unknown, d: number) => (typeof v === 'number' && Number.isFinite(v) ? v : d)
const pick = <T extends string>(v: unknown, allowed: readonly T[], d: T): T => (allowed.includes(v as T) ? (v as T) : d)

/** The form value for a stored `ad_markers` (defaults for anything missing or unknown). */
export function adMarkersFrom(raw: unknown): AdMarkers {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>
  const i = (r.insertion && typeof r.insertion === 'object' ? r.insertion : {}) as Record<string, unknown>
  const d = AD_DEFAULTS
  const styles = Array.isArray(r.styles) ? (r.styles as AdStyle[]).filter((s) => AD_STYLE_OPTIONS.some((o) => o.value === s)) : d.styles
  const triggers = Array.isArray(r.triggers)
    ? (r.triggers as AdTrigger[]).filter((t) => AD_TRIGGER_OPTIONS.some((o) => o.value === t))
    : d.triggers
  return {
    input: pick(r.input, ['passthrough', 'block'] as const, d.input),
    output_style: pick(r.output_style, ['source', 'selected'] as const, d.output_style),
    triggers,
    styles,
    cue_out_format: pick(r.cue_out_format, ['duration', 'plain'] as const, d.cue_out_format),
    cont_format: pick(r.cont_format, ['full', 'no_scte35', 'none'] as const, d.cont_format),
    insertion: {
      enabled: !!i.enabled,
      interval: num(i.interval, d.insertion.interval),
      duration: num(i.duration, d.insertion.duration),
      first_offset: num(i.first_offset, d.insertion.first_offset),
      count: num(i.count, d.insertion.count),
      command: pick(i.command, ['splice_insert', 'time_signal'] as const, d.insertion.command),
      segmentation_type_id: num(i.segmentation_type_id, d.insertion.segmentation_type_id),
      event_id_start: num(i.event_id_start, d.insertion.event_id_start),
      unique_program_id: num(i.unique_program_id, 0),
      avail_num: num(i.avail_num, 0),
      avails_expected: num(i.avails_expected, 0),
      upid_type: num(i.upid_type, 0),
      upid: typeof i.upid === 'string' ? i.upid : '',
      asset: i.asset && typeof i.asset === 'object' ? (i.asset as Record<string, string>) : {},
    },
  }
}

/** Problems the API would refuse, so the form can say so before saving. */
export function adMarkersProblems(a: AdMarkers): string[] {
  const out: string[] = []
  if ((a.input === 'passthrough' && a.output_style === 'selected') || a.insertion.enabled) {
    if (a.styles.length === 0) out.push('Pick at least one ad marker tag style')
  }
  if (a.input === 'passthrough' && a.triggers.length === 0) out.push('Pick at least one SCTE-35 trigger to pass through')
  const i = a.insertion
  if (i.enabled) {
    if (!(i.interval >= 10 && i.interval <= 86400)) out.push('Break interval must be 10 s to 24 h')
    if (!(i.duration >= 0 && i.duration <= 3600)) out.push('Break duration must be 0 to 3600 s')
    if (i.duration >= i.interval) out.push('Break duration must be shorter than the interval')
    if (!(i.first_offset >= 0 && i.first_offset <= 86400)) out.push('First break offset must be 0 s to 24 h')
    if (!(i.count >= 0)) out.push('Break count must be 0 (no limit) or more')
  }
  return out
}

/** "KEY=value, KEY2=value" <-> object, for the EXT-X-ASSET field. */
export function parseAssetPairs(text: string): Record<string, string> {
  const out: Record<string, string> = {}
  for (const part of text.split(',')) {
    const eq = part.indexOf('=')
    if (eq <= 0) continue
    const k = part.slice(0, eq).trim()
    if (k) out[k] = part.slice(eq + 1).trim()
  }
  return out
}

export function formatAssetPairs(asset: Record<string, string>): string {
  return Object.entries(asset).map(([k, v]) => `${k}=${v}`).join(', ')
}

/** One line for job details. */
export function describeAdMarkers(raw: unknown): string {
  const a = adMarkersFrom(raw)
  const parts = [a.input === 'passthrough' ? 'Input markers passed through' : 'Input markers removed']
  if (a.insertion.enabled) {
    parts.push(`${a.insertion.duration} s break every ${a.insertion.interval} s` +
      (a.insertion.count ? ` (${a.insertion.count} breaks)` : ''))
  }
  return parts.join(' · ')
}
