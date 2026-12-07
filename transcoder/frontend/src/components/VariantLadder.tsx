/**
 * The output ladder: one row per rendition, edited in place.
 *
 * Shared by VOD and Live (`mode` picks the option lists and defaults). A template fills the
 * ladder in one step; rows are added, edited and removed individually. Choosing AV1 reveals
 * the library, its speed preset and the fMP4 segment container — offering only the AV1
 * libraries this server's FFmpeg was built with.
 */

import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { api } from '../api/client'
import type { Variant } from '../api/types'
import { av1Meta, availableAv1Libraries, clampAv1Preset, isAv1, pickAv1Default } from '../lib/av1'
import { formatBitrate } from '../lib/format'
import {
  AUDIO_BITRATES,
  AUDIO_CODECS,
  FRAMERATES,
  GOPS,
  LEVELS,
  LIVE_DEFAULT_VARIANT,
  PROFILES,
  REFS,
  RESOLUTIONS,
  SAMPLE_RATES,
  VIDEO_CODECS,
  VOD_DEFAULT_VARIANT,
} from '../lib/prefill'
import { EmptyState, InlineAlert, cx } from './ui'
import { FieldGrid, NumberInput, SelectInput, SubSection } from './ui/forms'
import { IconEdit, IconPlus, IconTrash } from './ui/icons'

type Mode = 'vod' | 'live'

export function VariantLadder({
  mode,
  value,
  onChange,
  error,
}: {
  mode: Mode
  value: Variant[]
  onChange: (variants: Variant[]) => void
  error?: string
}) {
  const templates = useQuery({ queryKey: ['templates'], queryFn: api.templates, staleTime: Infinity })
  const av1 = useQuery({ queryKey: ['av1-encoders'], queryFn: api.av1Encoders, staleTime: 60_000 })
  const [template, setTemplate] = useState('')
  // null = closed; -1 = adding; n = editing row n
  const [editing, setEditing] = useState<{ index: number; draft: Variant } | null>(null)

  const applyTemplate = (key: string) => {
    setTemplate(key)
    const t = key ? templates.data?.[key] : undefined
    if (t) onChange(t.variants.map((v) => ({ ...v })))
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
          hint={templates.isError ? 'Templates could not be loaded.' : undefined}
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
                  <th className="text-right">Bitrate</th>
                  <th>FPS</th>
                  <th>GOP</th>
                  <th>Audio</th>
                  <th className="w-24" />
                </tr>
              </thead>
              <tbody>
                {value.map((v, i) => (
                  <tr key={i} className={cx(editing?.index === i && 'bg-brand-50')}>
                    <td className="font-mono text-small tabular">{v.width}×{v.height}</td>
                    <td>
                      <span className={isAv1(v.video_codec) ? 'chip-violet' : 'chip-blue'}>
                        {v.video_codec}
                      </span>
                      {isAv1(v.video_codec) && (
                        <span className="ml-1.5 font-mono text-micro text-ink-muted">
                          p{v.av1_preset ?? av1Meta(v.video_codec).default} · .{v.av1_segment_ext ?? 'm4s'}
                        </span>
                      )}
                    </td>
                    <td className="text-right font-mono text-small tabular">{formatBitrate(v.video_bitrate)}</td>
                    <td className="font-mono text-small">{v.framerate}</td>
                    <td className="font-mono text-small">{v.gop}</td>
                    <td className="text-small text-ink-soft">
                      {v.audio_codec} · <span className="font-mono">{Math.round(v.audio_bitrate / 1000)}k</span> ·{' '}
                      <span className="font-mono">{(v.sample_rate / 1000).toFixed(1)} kHz</span>
                    </td>
                    <td>
                      <div className="flex justify-end gap-1">
                        <button
                          type="button"
                          className="btn-quiet"
                          title="Edit rendition"
                          aria-label={`Edit rendition ${i + 1}`}
                          onClick={() => setEditing({ index: i, draft: { ...v } })}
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
        />
      )}
    </div>
  )
}

function VariantEditor({
  mode,
  title,
  draft,
  onChange,
  onSave,
  onCancel,
  av1Info,
}: {
  mode: Mode
  title: string
  draft: Variant
  onChange: (v: Variant) => void
  onSave: () => void
  onCancel: () => void
  av1Info: { available: string[] | null; default: string; all: string[] } | null
}) {
  const set = <K extends keyof Variant>(key: K, val: Variant[K]) => onChange({ ...draft, [key]: val })
  const av1 = isAv1(draft.video_codec)
  const available = av1Info?.available ?? null
  const libs = availableAv1Libraries(available)
  const av1Unavailable = Array.isArray(available) && available.length === 0
  const libMissing = av1 && Array.isArray(available) && !available.includes(draft.video_codec)
  const meta = av1Meta(draft.video_codec)
  const resolution = `${draft.width}x${draft.height}`
  const resolutions = RESOLUTIONS[mode].some((r) => r.value === resolution)
    ? RESOLUTIONS[mode]
    : [{ value: resolution, label: `${draft.width}×${draft.height}` }, ...RESOLUTIONS[mode]]
  const bitrateBad = !draft.video_bitrate || draft.video_bitrate < 100

  const codecOptions = VIDEO_CODECS.map((c) =>
    c.value === 'av1' && av1Unavailable ? { ...c, label: `${c.label} — not available on this server`, disabled: true } : c,
  )

  return (
    <div className="rounded-card border border-brand-200 bg-surface-raised p-4">
      <p className="card-title mb-4">{title}</p>

      <div className="space-y-5">
        <div>
          <p className="label mb-3">Video</p>
          <FieldGrid cols={4}>
            <SelectInput
              label="Resolution"
              value={resolution}
              options={resolutions}
              onChange={(r) => {
                const [w, h] = r.split('x').map(Number)
                onChange({ ...draft, width: w, height: h })
              }}
            />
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
                    av1_preset: av1Meta(lib).default,
                    av1_segment_ext: draft.av1_segment_ext ?? 'm4s',
                  })
                } else {
                  onChange({ ...draft, video_codec: c, av1_preset: null, av1_segment_ext: null })
                }
              }}
            />
            <NumberInput
              label="Bitrate (bps)"
              value={Number.isFinite(draft.video_bitrate) ? draft.video_bitrate : ''}
              min={100}
              step={100000}
              onChange={(n) => set('video_bitrate', n)}
              hint={bitrateBad ? undefined : formatBitrate(draft.video_bitrate)}
              error={bitrateBad ? 'At least 100 bps' : undefined}
            />
            <SelectInput
              label="Frame rate"
              value={String(draft.framerate)}
              options={FRAMERATES.some((f) => f.value === String(draft.framerate))
                ? FRAMERATES
                : [{ value: String(draft.framerate), label: `${draft.framerate} fps` }, ...FRAMERATES]}
              onChange={(f) => set('framerate', f)}
            />
            <SelectInput label="GOP" value={draft.gop} options={GOPS.some((g) => g.value === draft.gop) ? GOPS : [{ value: draft.gop, label: `${draft.gop} frames` }, ...GOPS]} onChange={(g) => set('gop', g)} />
            {!av1 && (
              <>
                <SelectInput label="Profile" value={draft.profile ?? 'main'} options={PROFILES} onChange={(p) => set('profile', p)} />
                <SelectInput label="Level" value={draft.level ?? '4.1'} options={LEVELS} onChange={(l) => set('level', l)} />
                <SelectInput label="Reference frames" value={draft.reference_frames ?? 4} options={REFS} onChange={(r) => set('reference_frames', r)} />
              </>
            )}
          </FieldGrid>
        </div>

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
              value={draft.audio_bitrate}
              options={AUDIO_BITRATES.some((b) => b.value === draft.audio_bitrate) ? AUDIO_BITRATES : [{ value: draft.audio_bitrate, label: `${Math.round(draft.audio_bitrate / 1000)} kbps` }, ...AUDIO_BITRATES]}
              onChange={(b) => set('audio_bitrate', b)}
            />
            <SelectInput label="Sample rate" value={draft.sample_rate} options={SAMPLE_RATES} onChange={(s) => set('sample_rate', s)} />
          </FieldGrid>
        </SubSection>
      </div>

      <div className="mt-5 flex flex-wrap justify-end gap-2">
        <button type="button" className="btn-ghost" onClick={onCancel}>
          Cancel
        </button>
        <button type="button" className="btn-primary" disabled={bitrateBad} onClick={onSave}>
          Save rendition
        </button>
      </div>
    </div>
  )
}
