/**
 * Live ad markers: what happens to markers that arrive in the input (pass through or remove),
 * the HLS tags written, and scheduled ad break insertion. Advanced SCTE-35 fields sit behind a
 * disclosure.
 */
import { useState } from 'react'
import { SegmentedControl } from './ui'
import { CheckboxField, FieldGrid, NumberInput, SelectInput, SubSection, TextInput, Toggle } from './ui/forms'
import { CollapsibleCard } from './CollapsibleCard'
import {
  AD_STYLE_OPTIONS,
  AD_TRIGGER_OPTIONS,
  formatAssetPairs,
  parseAssetPairs,
  SEGMENTATION_TYPES,
  UPID_TYPES,
  type AdMarkers,
  type AdStyle,
  type AdTrigger,
} from '../lib/adMarkers'

export function AdMarkersCard({
  step,
  value,
  onChange,
  disabled,
  problems,
}: {
  step: number
  value: AdMarkers
  onChange: (v: AdMarkers) => void
  disabled?: boolean
  problems: string[]
}) {
  const [assetText, setAssetText] = useState(() => formatAssetPairs(value.insertion.asset))
  const set = (patch: Partial<AdMarkers>) => onChange({ ...value, ...patch })
  const ins = value.insertion
  const setIns = (patch: Partial<AdMarkers['insertion']>) => onChange({ ...value, insertion: { ...ins, ...patch } })
  const toggleStyle = (s: AdStyle, on: boolean) =>
    set({ styles: on ? [...value.styles, s] : value.styles.filter((x) => x !== s) })
  const toggleTrigger = (t: AdTrigger, on: boolean) =>
    set({ triggers: on ? [...value.triggers, t] : value.triggers.filter((x) => x !== t) })
  const stylesUsed = ins.enabled || (value.input === 'passthrough' && value.output_style === 'selected')
  const chip = ins.enabled ? 'Inserting' : value.input === 'passthrough' ? 'Passthrough' : 'Off'

  return (
    <CollapsibleCard step={step} title="Ad markers" defaultOpen={ins.enabled || value.input === 'passthrough'}
      status={<span className={chip === 'Off' ? 'chip-neutral' : 'chip-violet'}>{chip}</span>}>
      {disabled ? (
        <p className="text-small text-ink-muted">Ad markers need an HLS output.</p>
      ) : (
        <>
          <div>
            <p className="field-label">Markers in the input</p>
            <SegmentedControl
              ariaLabel="Markers in the input"
              value={value.input}
              options={[{ value: 'passthrough', label: 'Pass through' }, { value: 'block', label: 'Remove' }]}
              onChange={(v) => set({ input: v as AdMarkers['input'] })}
            />
            <p className="mt-1 text-[11px] text-ink-faint">
              {value.input === 'passthrough'
                ? 'Cue tags and SCTE-35 from the input are written on the matching output segments.'
                : 'Cue tags and SCTE-35 from the input are dropped. The picture is not changed.'}
            </p>
          </div>

          {value.input === 'passthrough' && (
            <SubSection title="Passthrough">
              <FieldGrid cols={2}>
                <SelectInput label="Output tags" value={value.output_style}
                  options={[{ value: 'source', label: 'Same as the input' }, { value: 'selected', label: 'Convert to the styles below' }]}
                  onChange={(v) => set({ output_style: v as AdMarkers['output_style'] })} />
              </FieldGrid>
              <p className="field-label mt-3">SCTE-35 messages that count as ad breaks</p>
              <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
                {AD_TRIGGER_OPTIONS.map((t) => (
                  <CheckboxField key={t.value} label={t.label} checked={value.triggers.includes(t.value)}
                    onChange={(on) => toggleTrigger(t.value, on)} />
                ))}
              </div>
            </SubSection>
          )}

          <SubSection title="Insert ad breaks" actions={
            <Toggle label={ins.enabled ? 'On' : 'Off'} checked={ins.enabled} onChange={(v) => setIns({ enabled: v })} />
          }>
            {ins.enabled ? (
              <FieldGrid cols={4}>
                <NumberInput label="Every (s)" value={ins.interval} min={10} max={86400}
                  onChange={(n) => setIns({ interval: n })} />
                <NumberInput label="Break length (s)" value={ins.duration} min={0} max={3600}
                  onChange={(n) => setIns({ duration: n })} />
                <NumberInput label="First break after (s)" value={ins.first_offset} min={0} max={86400}
                  onChange={(n) => setIns({ first_offset: n })} />
                <NumberInput label="Number of breaks" value={ins.count} min={0} hint="0 = while the channel runs"
                  onChange={(n) => setIns({ count: Number.isNaN(n) ? 0 : n })} />
              </FieldGrid>
            ) : (
              <p className="text-[11px] text-ink-faint">Breaks can also be started from the job details while the channel runs.</p>
            )}
          </SubSection>

          {stylesUsed && (
            <SubSection title="Tags written">
              <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
                {AD_STYLE_OPTIONS.map((s) => (
                  <CheckboxField key={s.value} label={s.label} description={s.hint}
                    checked={value.styles.includes(s.value)} onChange={(on) => toggleStyle(s.value, on)} />
                ))}
              </div>
              <FieldGrid cols={3}>
                <SelectInput label="CUE-OUT form" value={value.cue_out_format}
                  options={[{ value: 'duration', label: 'CUE-OUT:DURATION=60.000' }, { value: 'plain', label: 'CUE-OUT:60.000' }]}
                  onChange={(v) => set({ cue_out_format: v as AdMarkers['cue_out_format'] })} />
                <SelectInput label="CUE-OUT-CONT" value={value.cont_format}
                  options={[
                    { value: 'full', label: 'Elapsed, duration, SCTE35' },
                    { value: 'no_scte35', label: 'Elapsed, duration' },
                    { value: 'none', label: 'Not written' },
                  ]}
                  onChange={(v) => set({ cont_format: v as AdMarkers['cont_format'] })} />
                {value.styles.includes('asset') && (
                  <TextInput label="EXT-X-ASSET values" mono value={assetText} placeholder="CAID=12345, GENRE=CV"
                    onChange={(t) => { setAssetText(t); setIns({ asset: parseAssetPairs(t) }) }} />
                )}
              </FieldGrid>
            </SubSection>
          )}

          {ins.enabled && (
            <details className="border-t border-surface-line pt-3">
              <summary className="cursor-pointer text-small font-semibold text-ink">SCTE-35 message</summary>
              <div className="mt-3">
                <FieldGrid cols={4}>
                  <SelectInput label="Command" value={ins.command}
                    options={[{ value: 'splice_insert', label: 'splice_insert' }, { value: 'time_signal', label: 'time_signal' }]}
                    onChange={(v) => setIns({ command: v as AdMarkers['insertion']['command'] })} />
                  {ins.command === 'time_signal' && (
                    <SelectInput label="Segmentation type" value={ins.segmentation_type_id} options={SEGMENTATION_TYPES}
                      onChange={(v) => setIns({ segmentation_type_id: Number(v) })} />
                  )}
                  <NumberInput label="First event id" value={ins.event_id_start} min={0}
                    onChange={(n) => setIns({ event_id_start: n })} />
                  <NumberInput label="Program id" value={ins.unique_program_id} min={0} max={65535}
                    onChange={(n) => setIns({ unique_program_id: n })} />
                  <NumberInput label="Avail number" value={ins.avail_num} min={0} max={255}
                    onChange={(n) => setIns({ avail_num: n })} />
                  <NumberInput label="Avails expected" value={ins.avails_expected} min={0} max={255}
                    onChange={(n) => setIns({ avails_expected: n })} />
                  <SelectInput label="UPID type" value={ins.upid_type} options={UPID_TYPES}
                    onChange={(v) => setIns({ upid_type: Number(v) })} />
                  {ins.upid_type !== 0 && (
                    <TextInput label="UPID" mono value={ins.upid} onChange={(t) => setIns({ upid: t })} />
                  )}
                </FieldGrid>
              </div>
            </details>
          )}

          {problems.length > 0 && (
            <ul className="list-disc pl-5 text-small text-pink-600">{problems.map((p) => <li key={p}>{p}</li>)}</ul>
          )}
        </>
      )}
    </CollapsibleCard>
  )
}
