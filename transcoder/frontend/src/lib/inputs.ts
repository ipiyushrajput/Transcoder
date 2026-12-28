/** The inputs of a live channel (backend/live_inputs.py): a named list, one on air. */
import type { LiveInputForm } from '../api/types'

export interface LiveInput {
  id: string
  name: string
  url: string
  type: string
  loop: boolean
}

export interface LiveInputsStatus {
  items: LiveInput[]
  default_input: string
  auto_switch: boolean
  /** The input on air. */
  active: string
  switching: { input: string; automatic: boolean; seconds: number } | null
  /** Why the last switch did not happen. */
  error: { input: string; message: string; at: number } | null
  max: number
}

export interface InputCheck {
  ok: boolean
  message: string
  image?: string
  width?: number | null
  height?: number | null
  fps?: number | null
  codec?: string | null
  has_audio?: boolean
}

/** The form's inputs beside the first one, which stays in LiveInputForm: a channel with one
 * input is set up, and sent, as it always was. */
export interface MoreInputs {
  firstId: string
  firstName: string
  items: LiveInput[]
  defaultId: string
  autoSwitch: boolean
}

export const MAX_INPUTS = 10
export const NO_MORE_INPUTS: MoreInputs = { firstId: 'main', firstName: 'Input 1', items: [], defaultId: 'main', autoSwitch: false }

export const newInputId = () => `i${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`

/** A new input with a name nobody has yet. */
export function newInput(names: string[], type = 'HLS'): LiveInput {
  let n = names.length + 1
  while (names.some((x) => x.trim().toLowerCase() === `input ${n}`)) n++
  return { id: newInputId(), name: `Input ${n}`, url: '', type, loop: false }
}

export function allInputs(first: LiveInputForm, more: MoreInputs): LiveInput[] {
  return [{ id: more.firstId, name: more.firstName, url: first.input_url, type: first.input_type, loop: first.loop_input }, ...more.items]
}

export function defaultInput(first: LiveInputForm, more: MoreInputs): LiveInput {
  const all = allInputs(first, more)
  return all.find((i) => i.id === more.defaultId) ?? all[0]
}

/** What the request carries: nothing extra for a single input. */
export function inputsPayload(first: LiveInputForm, more: MoreInputs) {
  if (!more.items.length) return {}
  const main = defaultInput(first, more)
  return {
    inputs: allInputs(first, more), default_input: main.id, auto_switch: more.autoSwitch,
    input_url: main.url, input_type: main.type, loop_input: main.loop,
  }
}

/** The stored list for the form; null when the job has a single input. */
export function inputsFrom(raw: unknown): { first: Pick<LiveInputForm, 'input_url' | 'input_type' | 'loop_input'>; more: MoreInputs } | null {
  const o = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>
  const items = (Array.isArray(o.inputs) ? o.inputs : [])
    .filter((i) => i && typeof i === 'object' && typeof i.id === 'string' && typeof i.url === 'string')
    .map((i) => ({ id: i.id, name: String(i.name ?? i.id), url: i.url, type: String(i.type ?? 'HLS').toUpperCase(), loop: !!i.loop }))
  if (items.length < 2) return null
  const [a, ...rest] = items
  const want = String(o.default_input ?? '')
  return {
    first: { input_url: a.url, input_type: a.type, loop_input: a.loop },
    more: { firstId: a.id, firstName: a.name, items: rest, defaultId: items.some((i) => i.id === want) ? want : a.id, autoSwitch: !!o.auto_switch },
  }
}

/** Why this input cannot be used next to the others, or ''. */
export function inputProblem(i: LiveInput, others: LiveInput[]): string {
  const name = i.name.trim()
  if (!name) return 'Give the input a name'
  if (name.length > 60) return 'The name can have 60 characters at most'
  if (others.some((x) => x.id !== i.id && x.name.trim().toLowerCase() === name.toLowerCase())) return `Another input is called ${name}`
  if (!i.url.trim()) return `Enter the URL of ${name}`
  return ''
}

export const describeCheck = (c: InputCheck) =>
  [c.width && c.height ? `${c.width}×${c.height}` : '', c.fps ? `${c.fps} fps` : '', c.codec ?? '', c.has_audio ? 'with sound' : 'no sound']
    .filter(Boolean).join(' · ')
