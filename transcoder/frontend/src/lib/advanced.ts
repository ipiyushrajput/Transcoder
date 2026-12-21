/**
 * Advanced configuration (backend/advanced_options.py). The fields and their defaults come
 * from GET /api/options/advanced; a job sends only the values the user changed.
 */

export type AdvancedValue = number | boolean | string
export type AdvancedValues = Record<string, AdvancedValue>

export interface AdvancedField {
  key: string
  group: 'video' | 'audio' | 'hls' | 'input'
  label: string
  type: 'int' | 'float' | 'bool' | 'choice' | 'text'
  min?: number
  max?: number
  choices?: string[]
  pattern?: string
  help?: string
  default: AdvancedValue | null
}

export const ADVANCED_GROUPS: { key: AdvancedField['group']; title: string }[] = [
  { key: 'video', title: 'Video encoder' },
  { key: 'audio', title: 'Audio' },
  { key: 'hls', title: 'HLS packaging' },
  { key: 'input', title: 'Input' },
]

/** Keep only values that differ from the default (and drop keys the schema no longer has). */
export function changedOnly(values: AdvancedValues, fields: AdvancedField[]): AdvancedValues {
  const out: AdvancedValues = {}
  for (const f of fields) {
    const v = values[f.key]
    if (v === undefined || v === null || (typeof v === 'number' && Number.isNaN(v))) continue
    if (v === f.default) continue
    if (f.default === null && v === '') continue
    out[f.key] = v
  }
  return out
}

/** Problems the API would refuse. */
export function advancedProblems(values: AdvancedValues, fields: AdvancedField[]): string[] {
  const out: string[] = []
  for (const f of fields) {
    const v = values[f.key]
    if (v === undefined) continue
    if ((f.type === 'int' || f.type === 'float') && typeof v === 'number') {
      if (Number.isNaN(v)) out.push(`${f.label}: enter a number`)
      else if ((f.min !== undefined && v < f.min) || (f.max !== undefined && v > f.max)) out.push(`${f.label}: ${f.min} to ${f.max}`)
      else if (f.type === 'int' && !Number.isInteger(v)) out.push(`${f.label}: a whole number`)
    }
    if (f.type === 'text' && typeof v === 'string' && f.pattern && !new RegExp(f.pattern).test(v)) out.push(`${f.label}: not valid`)
  }
  return out
}

export function advancedFrom(raw: unknown): AdvancedValues {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {}
  const out: AdvancedValues = {}
  for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
    if (typeof v === 'number' || typeof v === 'boolean' || typeof v === 'string') out[k] = v
  }
  return out
}

export function describeDefault(f: AdvancedField): string {
  if (f.default === null || f.default === '') return 'Default: not set'
  if (typeof f.default === 'boolean') return `Default: ${f.default ? 'on' : 'off'}`
  return `Default: ${f.default}`
}
