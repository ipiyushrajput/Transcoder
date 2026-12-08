/**
 * Job-level picture & sound options, shared by VOD and Live: deinterlacing, how the source is
 * fitted into each rendition, the output aspect, colour tags, audio sample rate and channels.
 * Each offers "Follow source" (or Auto) first. VOD adds loudness normalisation and thumbnails.
 */

import { useState } from 'react'
import type { EncodeOptions, SourceInfo, VodExtras } from '../api/types'
import {
  ASPECT_MODES,
  AUDIO_CHANNELS,
  AUDIO_SAMPLE_RATES,
  COLORS,
  DEINTERLACE_MODES,
  OUTPUT_ASPECTS,
} from '../lib/prefill'
import { CheckboxField, FieldGrid, NumberInput, SelectInput, SubSection, TextInput } from './ui/forms'

const PRESET_ASPECTS = OUTPUT_ASPECTS.map((a) => a.value).filter((a) => a !== 'custom')

export function EncodingOptions({
  value,
  onChange,
  source,
  extras,
  onExtrasChange,
}: {
  value: EncodeOptions
  onChange: (o: EncodeOptions) => void
  source?: SourceInfo | null
  /** VOD only. */
  extras?: VodExtras
  onExtrasChange?: (e: VodExtras) => void
}) {
  const set = <K extends keyof EncodeOptions>(k: K, v: EncodeOptions[K]) => onChange({ ...value, [k]: v })
  const [customAspect, setCustomAspect] = useState(!PRESET_ASPECTS.includes(value.output_aspect))
  const aspectSelect = customAspect || !PRESET_ASPECTS.includes(value.output_aspect) ? 'custom' : value.output_aspect
  const srcAudio = source?.sampleRate ? `${(source.sampleRate / 1000).toFixed(1)} kHz` : undefined
  const srcCh = source?.channels ? `${source.channels} ch` : undefined
  const setX = <K extends keyof VodExtras>(k: K, v: VodExtras[K]) => extras && onExtrasChange?.({ ...extras, [k]: v })

  return (
    <SubSection title="Picture & sound (all renditions)">
      <FieldGrid cols={3}>
        <SelectInput label="Deinterlace" value={value.deinterlace} options={DEINTERLACE_MODES}
          hint="Auto reads the source's field order and deinterlaces only interlaced input."
          onChange={(v) => set('deinterlace', v as EncodeOptions['deinterlace'])} />
        <SelectInput label="Aspect handling" value={value.aspect_mode} options={ASPECT_MODES}
          hint="How the source fits each rendition's box."
          onChange={(v) => set('aspect_mode', v as EncodeOptions['aspect_mode'])} />
        <SelectInput label="Output aspect" value={aspectSelect} options={OUTPUT_ASPECTS}
          hint="Other than per-rendition, each width is recomputed from its height."
          onChange={(v) => {
            if (v === 'custom') {
              setCustomAspect(true)
              set('output_aspect', '16:9')
            } else {
              setCustomAspect(false)
              set('output_aspect', v)
            }
          }} />
        {aspectSelect === 'custom' && (
          <TextInput label="Custom aspect (W:H)" mono value={value.output_aspect} placeholder="e.g. 1.85:1"
            onChange={(v) => set('output_aspect', v)} />
        )}
        <SelectInput label="Colour tags" value={value.color} options={COLORS}
          hint="Signals primaries, transfer and matrix; pixels are not converted."
          onChange={(v) => set('color', v)} />
        <SelectInput label="Audio sample rate" value={value.audio_sample_rate}
          options={AUDIO_SAMPLE_RATES.map((o) => (o.value === 'source' && srcAudio ? { ...o, label: `Follow source (${srcAudio})` } : o))}
          onChange={(v) => set('audio_sample_rate', v)} />
        <SelectInput label="Audio channels" value={value.audio_channels}
          options={AUDIO_CHANNELS.map((o) => (o.value === 'source' && srcCh ? { ...o, label: `Follow source (${srcCh})` } : o))}
          onChange={(v) => set('audio_channels', v)} />
      </FieldGrid>

      {extras && onExtrasChange && (
        <div className="mt-5 space-y-4">
          <CheckboxField
            checked={extras.loudnorm_enabled}
            onChange={(v) => setX('loudnorm_enabled', v)}
            label="Normalise loudness (EBU R128, two-pass)"
            description="Measures the programme first, then applies a linear gain to reach the target."
          />
          {extras.loudnorm_enabled && (
            <FieldGrid cols={3}>
              <NumberInput label="Integrated (LUFS)" value={extras.loudnorm_i} min={-70} max={-5} step={0.5}
                onChange={(n) => setX('loudnorm_i', Number.isNaN(n) ? -23 : n)} />
              <NumberInput label="Loudness range (LU)" value={extras.loudnorm_lra} min={1} max={50} step={0.5}
                onChange={(n) => setX('loudnorm_lra', Number.isNaN(n) ? 7 : n)} />
              <NumberInput label="True peak (dBTP)" value={extras.loudnorm_tp} min={-9} max={0} step={0.5}
                onChange={(n) => setX('loudnorm_tp', Number.isNaN(n) ? -2 : n)} />
            </FieldGrid>
          )}
          <CheckboxField
            checked={extras.thumbnails_enabled}
            onChange={(v) => setX('thumbnails_enabled', v)}
            label="Thumbnails"
            description="A 320-px-wide JPEG every 10 seconds, in thumbnails/ next to the playlists."
          />
        </div>
      )}
    </SubSection>
  )
}
