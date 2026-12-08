/**
 * The output ladder: one row per rendition, edited in place.
 *
 * Shared by VOD and Live. A template fills the ladder; every value stays editable. Where a
 * value can come from the input — resolution, frame rate, video format — the first choice is
 * "Follow source"; the job keeps that literally and the server resolves it from a probe of the
 * input when the job starts. Each list also offers the usual presets and, where it makes
 * sense, "Custom…" with a free entry. Choosing AV1 reveals the library, its speed preset and
 * the fMP4 segment container — offering only the AV1 libraries this server's FFmpeg has.
 */

import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { api } from '../api/client'
import type { SourceInfo, Variant } from '../api/types'
import { av1Meta, availableAv1Libraries, clampAv1Preset, isAv1, pickAv1Default } from '../lib/av1'
import { formatBitrate } from '../lib/format'
import {
  AUDIO_BITRATES,
  AUDIO_CODECS,
  FRAMERATES,
  GOP_SECONDS,
  LEVELS,
  LIVE_DEFAULT_VARIANT,
  LIVE_PRESETS,
  PROFILES,
  REFS,
  RESOLUTIONS,
  VIDEO_CODECS,
  VIDEO_FORMATS,
  VOD_DEFAULT_VARIANT,
  VOD_PRESETS,
  cleanVariant,
} from '../lib/prefill'
import { describeFps, describeGop, describeResolution, isSourceResolution, variantProblem } from '../lib/variant'
import { EmptyState, InlineAlert, SegmentedControl, cx } from './ui'
import { FieldGrid, NumberInput, SelectInput, SubSection, TextInput } from './ui/forms'
import { IconEdit, IconPlus, IconTrash } from './ui/icons'

type Mode = 'vod' | 'live'
const CUSTOM = 'custom'

export function VariantLadder({
  mode,
  value,
  onChange,
  error,
  source,
  segmentLength,
}: {
  mode: Mode
  value: Variant[]
  onChange: (variants: Variant[]) => void
  error?: string
  /** What the last Validate found in the input, for "Follow source (…)" hints. */
  source?: SourceInfo | null
  segmentLength: number
}) {
  const templates = useQuery({ queryKey: ['templates'], queryFn: api.templates, staleTime: Infinity })
  const av1 = useQuery({ queryKey: ['av1-encoders'], queryFn: api.av1Encoders, staleTime: 60_000 })
  const [template, setTemplate] = useState('')
  // null = closed; -1 = adding; n = editing row n
  const [editing, setEditing] = useState<{ index: number; draft: Variant } | null>(null)

  const applyTemplate = (key: string) => {
    setTemplate(key)
    const t = key ? templates.data?.[key] : undefined
    if (t) onChange(t.variants.map((v) => cleanVariant(v)))
  }

  const defaults = mode === 'vod' ? VOD_DEFAULT_VARIANT : LIVE_DEFAULT_VARIANT
  const saveDraft = () => {
    if (!editing) return
    const next = [...value]
    if (editing.index < 0) next.push(editing.draft)
    else next[editing.index] = editing.draft
    onChange(next)
    setEditing(null)
  }

  const templateOptions = [
    { value: '', label: '— Choose a template —' },
    ...Object.entries(templates.data ?? {}).map(([k, t]) => ({ value: k, label: t.label })),
  ]

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end gap-3">
        <SelectInput
          className="min-w-[260px] flex-1 sm:flex-none"
          label="Quick template"
          value={template}
          onChange={applyTemplate}
          options={templateOptions}
          hint={templates.isError ? 'Templates could not be loaded.' : 'Fills the ladder; every value stays editable.'}
        />
        <div className="flex-1" />
        <button
          type="button"
          className="btn-ghost"
          disabled={!!editing}
          onClick={() => setEditing({ index: -1, draft: { ...defaults } })}
        >
          <IconPlus size={15} />
          Add rendition
        </button>
      </div>

      {error && <InlineAlert tone="error">{error}</InlineAlert>}

      {value.length === 0 && !editing ? (
        <div className="rounded-tile border border-dashed border-surface-lineStrong">
          <EmptyState
            title="No renditions yet"
            detail="Choose a template to fill the ladder, or add renditions one at a time."
          />
        </div>
      ) : (
        value.length > 0 && (
          <div className="overflow-x-auto rounded-tile border border-surface-line">
            <table className="table">
              <thead>
                <tr>
                  <th>Resolution</th>
                  <th>Video</th>
                  <th className="text-right">Rate</th>
                  <th>FPS</th>
                  <th>GOP</th>
                  <th>Format</th>
                  <th>Audio</th>
                  <th className="w-24" />
                </tr>
              </thead>
              <tbody>
                {value.map((v, i) => (
                  <tr key={i} className={cx(editing?.index === i && 'bg-brand-50')}>
                    <td className="font-mono text-small tabular">
                      {isSourceResolution(v) ? <span className="chip-clean">Source</span> : describeResolution(v)}
                    </td>
                    <td>
                      <span className={isAv1(v.video_codec) ? 'chip-violet' : 'chip-blue'}>{v.video_codec}</span>
                      {isAv1(v.video_codec) && (
                        <span className="ml-1.5 font-mono text-micro text-ink-muted">
                          p{v.av1_preset ?? av1Meta(v.video_codec).default} · .{v.av1_segment_ext ?? 'm4s'}
                        </span>
                      )}
                    </td>
                    <td className="text-right font-mono text-small tabular">
                      {v.rate_control === 'crf'
                        ? `CRF ${v.crf ?? '?'} ≤ ${formatBitrate(v.maxrate || v.video_bitrate || 0)}`
                        : formatBitrate(v.video_bitrate ?? 0)}
                    </td>
                    <td className="font-mono text-small">{describeFps(v.framerate)}</td>
                    <td className="font-mono text-small">{describeGop(v.gop_seconds, segmentLength)}</td>
                    <td className="text-small text-ink-soft">
                      {(VIDEO_FORMATS.find((f) => f.value === (v.video_format ?? 'source'))?.label ?? v.video_format ?? '')
                        .replace(' · TV range', '')}
                    </td>
                    <td className="text-small text-ink-soft">
                      {v.audio_codec} · <span className="font-mono">{Math.round(v.audio_bitrate / 1000)}k</span>
                    </td>
                    <td>
                      <div className="flex justify-end gap-1">
                        <button
                          type="button"
                          className="btn-quiet"
                          title="Edit rendition"
                          aria-label={`Edit rendition ${i + 1}`}
                          onClick={() => setEditing({ index: i, draft: cleanVariant(v) })}
                        >
                          <IconEdit size={15} />
                        </button>
                        <button
                          type="button"
                          className="btn-quiet text-pink-600 hover:bg-pink-50"
                          title="Remove rendition"
                          aria-label={`Remove rendition ${i + 1}`}
                          onClick={() => onChange(value.filter((_, idx) => idx !== i))}
                        >
                          <IconTrash size={15} />
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      )}

      {editing && (
        <VariantEditor
          mode={mode}
          title={editing.index < 0 ? 'New rendition' : `Rendition ${editing.index + 1}`}
          draft={editing.draft}
          onChange={(draft) => setEditing({ ...editing, draft })}
          onSave={saveDraft}
          onCancel={() => setEditing(null)}
          av1Info={av1.data ?? null}
          source={source ?? null}
          segmentLength={segmentLength}
        />
      )}
    </div>
  )
}

function sourceSuffix(text: string | undefined) {
  return text ? ` (${text})` : ''
}

function VariantEditor({
  mode,
  title,
  draft,
  onChange,
  onSave,
  onCancel,
  av1Info,
  source,
  segmentLength,
}: {
  mode: Mode
  title: string
  draft: Variant
  onChange: (v: Variant) => void
  onSave: () => void
  onCancel: () => void
  av1Info: { available: string[] | null; default: string; all: string[] } | null
  source: SourceInfo | null
  segmentLength: number
}) {
  const set = <K extends keyof Variant>(key: K, val: Variant[K]) => onChange({ ...draft, [key]: val })
  const av1 = isAv1(draft.video_codec)
  const available = av1Info?.available ?? null
  const libs = availableAv1Libraries(available)
  const av1Unavailable = Array.isArray(available) && available.length === 0
  const libMissing = av1 && Array.isArray(available) && !available.includes(draft.video_codec)
  const meta = av1Meta(draft.video_codec)
  const problem = variantProblem(draft)

  // --- resolution: source / preset / custom
  const srcRes = isSourceResolution(draft)
  const resKey = srcRes ? 'source' : `${draft.width}x${draft.height}`
  const presetRes = RESOLUTIONS[mode].some((r) => r.value === resKey)
  const [customRes, setCustomRes] = useState(!srcRes && !presetRes && draft.width !== null)
  const resValue = srcRes ? 'source' : customRes || !presetRes ? CUSTOM : resKey
  const sourceSize = source?.width && source?.height ? `${source.width}×${source.height}` : undefined

  // --- frame rate: source / half / preset / custom
  const fr = String(draft.framerate ?? 'source')
  const presetFr = ['source', 'half', ...FRAMERATES.map((f) => f.value)].includes(fr)
  const [customFr, setCustomFr] = useState(!presetFr)
  const frValue = customFr || !presetFr ? CUSTOM : fr
  const srcFps = source?.fps

  // --- GOP: segment length / preset / custom
  const gop = draft.gop_seconds === null || draft.gop_seconds === undefined ? 'source' : String(draft.gop_seconds)
  const presetGop = gop === 'source' || GOP_SECONDS.some((g) => g.value === gop)
  const [customGop, setCustomGop] = useState(!presetGop)
  const gopValue = customGop || !presetGop ? CUSTOM : gop

  // --- audio bitrate: preset / custom
  const presetAb = AUDIO_BITRATES.some((b) => b.value === draft.audio_bitrate)
  const [customAb, setCustomAb] = useState(!presetAb)

  const codecOptions = VIDEO_CODECS.map((c) =>
    c.value === 'av1' && av1Unavailable ? { ...c, label: `${c.label} — not available on this server`, disabled: true } : c,
  )
  const profiles = PROFILES[draft.video_codec] ?? PROFILES.libx264
  const crf = draft.rate_control === 'crf' && !av1
  const presets = mode === 'vod' ? VOD_PRESETS : LIVE_PRESETS

  return (
    <div className="rounded-card border border-brand-200 bg-surface-raised p-4">
      <p className="card-title mb-4">{title}</p>

      <div className="space-y-5">
        <div>
          <p className="label mb-3">Picture</p>
          <FieldGrid cols={4}>
            <SelectInput
              label="Resolution"
              value={resValue}
              options={[
                { value: 'source', label: `Follow source${sourceSuffix(sourceSize)}` },
                ...RESOLUTIONS[mode],
                { value: CUSTOM, label: 'Custom…' },
              ]}
              onChange={(r) => {
                if (r === 'source') {
                  setCustomRes(false)
                  onChange({ ...draft, resolution: 'source', width: null, height: null })
                } else if (r === CUSTOM) {
                  setCustomRes(true)
                  const { resolution: _r, ...rest } = draft
                  void _r
                  onChange({ ...rest, width: draft.width ?? 1280, height: draft.height ?? 720 })
                } else {
                  setCustomRes(false)
                  const [w, h] = r.split('x').map(Number)
                  const { resolution: _r, ...rest } = draft
                  void _r
                  onChange({ ...rest, width: w, height: h })
                }
              }}
            />
            {resValue === CUSTOM && (
              <>
                <NumberInput label="Width (px)" value={draft.width ?? ''} min={16} max={7680} step={2}
                  error={draft.width && draft.width % 2 ? 'Even number' : undefined}
                  onChange={(n) => set('width', Number.isNaN(n) ? null : n)} />
                <NumberInput label="Height (px)" value={draft.height ?? ''} min={16} max={4320} step={2}
                  error={draft.height && draft.height % 2 ? 'Even number' : undefined}
                  onChange={(n) => set('height', Number.isNaN(n) ? null : n)} />
              </>
            )}
            <SelectInput
              label="Frame rate"
              value={frValue}
              options={[
                { value: 'source', label: `Follow source${sourceSuffix(srcFps ? `${srcFps} fps` : undefined)}` },
                { value: 'half', label: 'Half of source' },
                ...FRAMERATES,
                { value: CUSTOM, label: 'Custom…' },
              ]}
              onChange={(f) => {
                if (f === CUSTOM) {
                  setCustomFr(true)
                  if (fr === 'source' || fr === 'half') set('framerate', '25')
                } else {
                  setCustomFr(false)
                  set('framerate', f)
                }
              }}
            />
            {frValue === CUSTOM && (
              <TextInput label="Frame rate (fps)" mono value={fr} placeholder="e.g. 12.5 or 30000/1001"
                onChange={(v) => set('framerate', v)} />
            )}
            <SelectInput
              label="GOP"
              value={gopValue}
              options={[
                { value: 'source', label: `Segment length (${segmentLength} s)` },
                ...GOP_SECONDS,
                { value: CUSTOM, label: 'Custom…' },
              ]}
              hint="Keyframe interval. Segments and ad cue points always start on a keyframe."
              onChange={(g) => {
                if (g === CUSTOM) {
                  setCustomGop(true)
                  if (gop === 'source') set('gop_seconds', 2)
                } else {
                  setCustomGop(false)
                  set('gop_seconds', g === 'source' ? 'source' : Number(g))
                }
              }}
            />
            {gopValue === CUSTOM && (
              <NumberInput label="GOP (seconds)" value={Number(draft.gop_seconds) || ''} min={0.04} max={60} step={0.5}
                onChange={(n) => set('gop_seconds', Number.isNaN(n) ? 'source' : n)} />
            )}
            <SelectInput
              label="Video format"
              value={draft.video_format ?? 'source'}
              options={VIDEO_FORMATS.map((f) =>
                f.value === 'source' && source?.pixFmt ? { ...f, label: `Follow source (${source.pixFmt})` } : f)}
              hint="Bit depth and range. 10-bit needs H.264 High 10, HEVC Main 10 or AV1."
              onChange={(f) => set('video_format', f)}
            />
          </FieldGrid>
        </div>

        <SubSection title="Encoder">
          <FieldGrid cols={4}>
            <SelectInput
              label="Codec"
              value={av1 ? 'av1' : draft.video_codec}
              options={codecOptions}
              onChange={(c) => {
                if (c === 'av1') {
                  const lib = pickAv1Default(av1Info) ?? 'libsvtav1'
                  onChange({
                    ...draft,
                    video_codec: lib,
                    rate_control: 'cbr',
                    av1_preset: av1Meta(lib).default,
                    av1_segment_ext: draft.av1_segment_ext ?? 'm4s',
                  })
                } else {
                  onChange({ ...draft, video_codec: c, profile: 'auto', av1_preset: null, av1_segment_ext: null })
                }
              }}
            />
            {!av1 && (
              <div>
                <p className="field-label">Rate control</p>
                <SegmentedControl
                  ariaLabel="Rate control"
                  value={draft.rate_control ?? 'cbr'}
                  options={[{ value: 'cbr', label: 'CBR' }, { value: 'crf', label: 'Capped CRF' }]}
                  onChange={(m) => onChange({
                    ...draft,
                    rate_control: m as 'cbr' | 'crf',
                    crf: m === 'crf' ? draft.crf ?? 26 : draft.crf,
                    maxrate: m === 'crf' ? draft.maxrate ?? draft.video_bitrate : draft.maxrate,
                  })}
                />
              </div>
            )}
            {crf ? (
              <>
                <NumberInput label="CRF (0–51)" value={draft.crf ?? ''} min={0} max={51} step={0.1}
                  hint="Lower = better quality. Typical 20–28."
                  onChange={(n) => set('crf', Number.isNaN(n) ? null : n)} />
                <NumberInput label="Max rate (bps)" value={draft.maxrate ?? ''} min={100} step={100000}
                  hint={draft.maxrate ? formatBitrate(draft.maxrate) : 'Caps the bitrate (VBV)'}
                  onChange={(n) => set('maxrate', Number.isNaN(n) ? null : n)} />
              </>
            ) : (
              <NumberInput
                label="Bitrate (bps)"
                value={draft.video_bitrate ?? ''}
                min={100}
                step={100000}
                onChange={(n) => set('video_bitrate', Number.isNaN(n) ? null : n)}
                hint={draft.video_bitrate ? formatBitrate(draft.video_bitrate) : undefined}
              />
            )}
            {!av1 && (
              <>
                {!crf && (
                  <NumberInput label="Max rate (bps)" value={draft.maxrate ?? ''} min={100} step={100000}
                    hint="Empty = the bitrate (strict CBR)"
                    onChange={(n) => set('maxrate', Number.isNaN(n) ? null : n)} />
                )}
                <NumberInput label="Buffer size (bps)" value={draft.bufsize ?? ''} min={100} step={100000}
                  hint="Empty = 2 × max rate"
                  onChange={(n) => set('bufsize', Number.isNaN(n) ? null : n)} />
                <SelectInput label="Profile" value={draft.profile || 'auto'} options={profiles} onChange={(p) => set('profile', p)} />
                <SelectInput label="Level" value={draft.level || 'auto'} options={LEVELS} onChange={(l) => set('level', l)} />
                <SelectInput label="Preset" value={draft.preset ?? ''}
                  options={[{ value: '', label: 'Job default' }, ...presets]}
                  onChange={(p) => set('preset', p)} />
                <SelectInput label="Reference frames" value={draft.reference_frames ?? 4} options={REFS} onChange={(r) => set('reference_frames', r)} />
                <NumberInput label="Threads" value={draft.threads ?? 0} min={0} max={64}
                  hint="0 = automatic" onChange={(n) => set('threads', Number.isNaN(n) ? 0 : n)} />
                <TextInput className="md:col-span-2" label={`Extra ${draft.video_codec === 'libx265' ? 'x265' : 'x264'} params`} mono
                  value={draft.extra_params ?? ''} placeholder="e.g. aq-mode=3:psy-rd=1.0"
                  hint="Appended to the encoder parameters. key=value pairs separated by ':'."
                  onChange={(v) => set('extra_params', v)} />
              </>
            )}
          </FieldGrid>
        </SubSection>

        {av1 && (
          <SubSection title="AV1">
            <FieldGrid cols={3}>
              <SelectInput
                label="Library"
                value={draft.video_codec}
                options={[
                  ...libs.map((l) => ({ value: l.value, label: l.label })),
                  ...(libMissing ? [{ value: draft.video_codec, label: `${meta.label} (unavailable)` }] : []),
                ]}
                onChange={(lib) =>
                  onChange({ ...draft, video_codec: lib, av1_preset: clampAv1Preset(lib, draft.av1_preset) })
                }
              />
              <SelectInput
                label="Speed preset"
                value={draft.av1_preset ?? meta.default}
                options={Array.from({ length: meta.max + 1 }, (_, n) => ({
                  value: n,
                  label: `${n}${n === 0 ? ' · slowest, best' : n === meta.max ? ' · fastest' : ''}`,
                }))}
                onChange={(p) => set('av1_preset', p)}
              />
              <SelectInput
                label="Segment container"
                value={draft.av1_segment_ext ?? 'm4s'}
                options={[
                  { value: 'm4s', label: '.m4s (fMP4 / CMAF)' },
                  { value: 'mp4', label: '.mp4 (fMP4)' },
                ]}
                onChange={(ext) => set('av1_segment_ext', ext as 'm4s' | 'mp4')}
              />
            </FieldGrid>
            <div className="mt-3">
              {libMissing ? (
                <InlineAlert tone="warn">
                  {meta.label} is not available in this server&apos;s FFmpeg
                  {available && available.length ? ` (available: ${available.join(', ')})` : ''}. Pick an
                  available library or the job will be rejected.
                </InlineAlert>
              ) : (
                <InlineAlert tone="info">
                  {meta.hint}
                  {mode === 'live' ? ' For live, higher presets keep latency low.' : ''}
                </InlineAlert>
              )}
            </div>
          </SubSection>
        )}

        <SubSection title="Audio">
          <FieldGrid cols={3}>
            <SelectInput label="Codec" value={draft.audio_codec} options={AUDIO_CODECS[mode]} onChange={(c) => set('audio_codec', c)} />
            <SelectInput
              label="Bitrate"
              value={customAb || !presetAb ? -1 : draft.audio_bitrate}
              options={[...AUDIO_BITRATES, { value: -1, label: 'Custom…' }]}
              hint="Each rendition carries its own audio bitrate."
              onChange={(b) => {
                if (b === -1) setCustomAb(true)
                else {
                  setCustomAb(false)
                  set('audio_bitrate', b)
                }
              }}
            />
            {(customAb || !presetAb) && (
              <NumberInput label="Audio bitrate (bps)" value={draft.audio_bitrate} min={32000} max={512000} step={1000}
                onChange={(n) => set('audio_bitrate', Number.isNaN(n) ? 128000 : n)} />
            )}
          </FieldGrid>
          <p className="mt-2 text-micro text-ink-muted">
            Sample rate and channels are set for the whole job under Picture &amp; sound.
          </p>
        </SubSection>
      </div>

      {problem && <div className="mt-4"><InlineAlert tone="error">{problem}</InlineAlert></div>}
      <div className="mt-5 flex flex-wrap justify-end gap-2">
        <button type="button" className="btn-ghost" onClick={onCancel}>
          Cancel
        </button>
        <button type="button" className="btn-primary" disabled={!!problem} onClick={onSave}>
          Save rendition
        </button>
      </div>
    </div>
  )
}
