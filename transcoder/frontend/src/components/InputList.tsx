/** The inputs beside the first one, in the Live form. */
import { api } from '../api/client'
import type { LiveInputForm } from '../api/types'
import { allInputs, MAX_INPUTS, newInput, type LiveInput, type MoreInputs } from '../lib/inputs'
import { INPUT_PLACEHOLDERS, LIVE_INPUT_TYPES } from '../lib/prefill'
import { InputUrlField } from './InputUrlField'
import { CheckboxField, FieldGrid, SelectInput, TextInput } from './ui/forms'
import { IconPlus, IconTrash } from './ui/icons'

export function DefaultChoice({ name, checked, onChange }: { name: string; checked: boolean; onChange: () => void }) {
  return (
    <label className="flex cursor-pointer items-center gap-2 text-small text-ink">
      <input type="radio" name="default-input" className="h-4 w-4 accent-brand-600" checked={checked} onChange={onChange} aria-label={`Start with ${name}`} />
      Default
    </label>
  )
}

export function InputList({ first, value, onChange, error, disabled }: {
  first: LiveInputForm
  value: MoreInputs
  onChange: (v: MoreInputs) => void
  error?: string
  /** Why there can be only one input. */
  disabled?: string
}) {
  const set = (id: string, patch: Partial<LiveInput>) =>
    onChange({ ...value, items: value.items.map((i) => (i.id === id ? { ...i, ...patch } : i)) })
  const names = allInputs(first, value).map((i) => i.name)
  return (
    <div className="space-y-4 border-t border-surface-line pt-4">
      {value.items.map((i) => (
        <div key={i.id} className="space-y-3 rounded-tile border border-surface-line bg-surface-raised p-4">
          <div className="flex items-center justify-between gap-3">
            <DefaultChoice name={i.name} checked={value.defaultId === i.id} onChange={() => onChange({ ...value, defaultId: i.id })} />
            <button type="button" className="btn-quiet" title="Remove this input" aria-label={`Remove ${i.name}`}
              onClick={() => onChange({
                ...value, items: value.items.filter((x) => x.id !== i.id),
                defaultId: value.defaultId === i.id ? value.firstId : value.defaultId,
              })}><IconTrash size={15} /></button>
          </div>
          <FieldGrid cols={3}>
            <TextInput className="md:col-span-2" label="Input name" value={i.name} onChange={(v) => set(i.id, { name: v })} />
            <SelectInput label="Input type" value={i.type} options={LIVE_INPUT_TYPES} onChange={(v) => set(i.id, { type: v })} />
          </FieldGrid>
          <InputUrlField value={i.url} placeholder={INPUT_PLACEHOLDERS[i.type]} validate={api.validateLiveInput}
            onChange={(v) => set(i.id, { url: v })} />
          {!['RTMP', 'SRT'].includes(i.type) && (
            <CheckboxField checked={i.loop} onChange={(v) => set(i.id, { loop: v })} label="Loop input" />
          )}
        </div>
      ))}
      {error && <p className="text-small text-pink-600">{error}</p>}
      {disabled ? <p className="text-[11px] text-ink-faint">{disabled}</p> : (
        <div className="flex flex-wrap items-center justify-between gap-3">
          <button type="button" className="btn-ghost btn-sm" disabled={value.items.length + 1 >= MAX_INPUTS}
            onClick={() => onChange({ ...value, items: [...value.items, newInput(names, first.input_type)] })}>
            <IconPlus size={14} /> Add another input
          </button>
          <p className="text-[11px] text-ink-faint">Switch between inputs on air from job details</p>
        </div>
      )}
      {value.items.length > 0 && !disabled && (
        <CheckboxField checked={value.autoSwitch} onChange={(v) => onChange({ ...value, autoSwitch: v })}
          label="Switch to the next input if this one fails" description="When the input on air ends, fails or stops sending" />
      )}
    </div>
  )
}
