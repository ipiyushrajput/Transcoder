/**
 * "Advanced configuration": the encoder, audio, packaging and input settings the backend
 * otherwise sets by itself. Closed by default; every field shows its default, and only the
 * values changed from it are sent with the job.
 */
import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import { CollapsibleCard } from './CollapsibleCard'
import { Spinner } from './ui'
import { CheckboxField, FieldGrid, NumberInput, SelectInput, SubSection, TextInput } from './ui/forms'
import {
  ADVANCED_GROUPS,
  advancedProblems,
  changedOnly,
  describeDefault,
  type AdvancedField,
  type AdvancedValues,
} from '../lib/advanced'

export function AdvancedSettings({
  kind,
  step,
  value,
  onChange,
}: {
  kind: 'vod' | 'live'
  step: number
  value: AdvancedValues
  onChange: (v: AdvancedValues) => void
}) {
  const schema = useQuery({ queryKey: ['advanced-options'], queryFn: api.advancedOptions, staleTime: Infinity })
  const fields = schema.data?.[kind] ?? []
  const changed = Object.keys(changedOnly(value, fields)).length
  const problems = advancedProblems(value, fields)
  const set = (f: AdvancedField, v: AdvancedField['default'] | undefined) => {
    const next = { ...value }
    if (v === undefined || v === null || v === f.default) delete next[f.key]
    else next[f.key] = v
    onChange(next)
  }

  return (
    <CollapsibleCard step={step} title="Advanced configuration" defaultOpen={changed > 0}
      status={<span className={changed ? 'chip-violet' : 'chip-neutral'}>{changed ? `${changed} changed` : 'Defaults'}</span>}>
      {schema.isLoading && <Spinner size={14} label="Loading" />}
      {schema.isError && <p className="text-small text-pink-600">The settings could not be loaded.</p>}
      {fields.length > 0 && (
        <>
          <div className="flex justify-end">
            <button type="button" className="btn-ghost btn-sm" disabled={!changed} onClick={() => onChange({})}>
              Reset all to defaults
            </button>
          </div>
          {ADVANCED_GROUPS.map((g) => {
            const list = fields.filter((f) => f.group === g.key)
            if (!list.length) return null
            return (
              <SubSection key={g.key} title={g.title}>
                <FieldGrid cols={3}>
                  {list.map((f) => <Field key={f.key} field={f} value={value[f.key]} onChange={(v) => set(f, v)} />)}
                </FieldGrid>
              </SubSection>
            )
          })}
          {problems.length > 0 && (
            <ul className="list-disc pl-5 text-small text-pink-600">{problems.map((p) => <li key={p}>{p}</li>)}</ul>
          )}
        </>
      )}
    </CollapsibleCard>
  )
}

function Field({ field: f, value, onChange }: {
  field: AdvancedField
  value: AdvancedValues[string] | undefined
  onChange: (v: AdvancedField['default'] | undefined) => void
}) {
  const hint = f.help ? `${describeDefault(f)}. ${f.help}` : describeDefault(f)
  const current = value ?? f.default
  if (f.type === 'bool') {
    return (
      <CheckboxField label={f.label} description={hint} checked={Boolean(current)}
        onChange={(on) => onChange(on)} />
    )
  }
  if (f.type === 'choice') {
    return (
      <SelectInput label={f.label} hint={hint} value={String(current ?? f.choices?.[0] ?? '')}
        options={(f.choices ?? []).map((c) => ({ value: c, label: c === 'default' ? 'Encoder default' : c }))}
        onChange={(v) => onChange(v)} />
    )
  }
  if (f.type === 'text') {
    return <TextInput label={f.label} hint={hint} mono value={String(current ?? '')} onChange={(v) => onChange(v.trim())} />
  }
  return (
    <NumberInput label={f.label} hint={hint} min={f.min} max={f.max} step={f.type === 'float' ? 0.1 : 1}
      value={typeof current === 'number' ? current : ''}
      onChange={(n) => onChange(Number.isNaN(n) ? undefined : n)} />
  )
}
