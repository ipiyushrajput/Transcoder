/**
 * The overlay list and its editor: pick a type, give it a picture or text, say when it shows,
 * check the preview, apply. Used by the VOD and Live forms, where Apply adds to the job being
 * set up, and by job details, where Apply changes the running channel.
 */
import { useQuery } from '@tanstack/react-query'
import { useEffect, useMemo, useRef, useState } from 'react'
import { api, API_BASE } from '../api/client'
import {
  CORNERS,
  describeWindow,
  DIAGRAM,
  formatHms,
  newOverlayId,
  overlayLabel,
  overlayProblem,
  parseHms,
  toLocalField,
  type LiveOverlay,
  type Overlay,
  type OverlayKind,
  type OverlayOption,
  type OverlayType,
} from '../lib/overlays'
import { cx, InlineAlert, SegmentedControl, Spinner } from './ui'
import { CheckboxField, FieldGrid, NumberInput, SelectInput, TextArea, TextInput } from './ui/forms'
import { IconEdit, IconTrash, IconUpload } from './ui/icons'

const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone
const assetUrl = (o: { type: string; asset_id: string | null }) =>
  `${API_BASE}/overlays/assets/${encodeURIComponent(o.asset_id ?? `builtin-${o.type}`)}`

export function OverlayEditor({
  kind,
  value,
  onApply,
  length = null,
  running = false,
  smallest,
  onDraft,
}: {
  kind: OverlayKind
  value: (Overlay | LiveOverlay)[]
  /** Takes the whole new list. May reject (running channel): the message is shown. */
  onApply: (list: Overlay[]) => void | Promise<unknown>
  /** VOD output length in seconds, when known. */
  length?: number | null
  /** The channel is on air: starts need notice, and "in N seconds" is offered. */
  running?: boolean
  /** Height of the smallest rendition, for a legibility note. */
  smallest?: number
  /** Whether an overlay is being edited and not applied yet. */
  onDraft?: (open: boolean) => void
}) {
  const types = useQuery({ queryKey: ['overlay-types'], queryFn: api.overlayTypes, staleTime: Infinity })
  const [draft, setDraft] = useState<Overlay | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => { onDraft?.(!!draft) }, [draft, onDraft])

  const begin = (t: OverlayType) => {
    setError('')
    const options = { ...t.options }
    if (t.key === 'clock') options.tz_offset_minutes = -new Date().getTimezoneOffset()
    setDraft({ id: newOverlayId(), type: t.key, asset_id: null, all_time: false, start: null, end: null, options })
  }
  const apply = async (list: Overlay[]) => {
    setBusy(true)
    setError('')
    try {
      await onApply(list.map(({ id, type, asset_id, all_time, start, end, options }) => ({ id, type, asset_id, all_time, start, end, options })))
      return true
    } catch (e) {
      setError((e as Error).message)
      return false
    } finally {
      setBusy(false)
    }
  }
  const spec = types.data?.types.find((t) => t.key === draft?.type)
  const editing = draft && value.some((o) => o.id === draft.id)

  return (
    <div className="space-y-4">
      {value.length > 0 && (
        <ul className="divide-y divide-surface-line rounded-tile border border-surface-line">
          {value.map((o) => {
            const state = 'state' in o ? o.state : null
            return (
              <li key={o.id} className={cx('flex items-center gap-3 px-3 py-2', draft?.id === o.id && 'bg-surface-sunken')}>
                <img src={assetUrl(o)} alt="" loading="lazy" className="h-9 w-16 shrink-0 rounded border border-surface-line bg-black object-contain" />
                <div className="min-w-0 flex-1">
                  <p className="text-small font-semibold text-ink">{overlayLabel(o.type)}{detailOf(o) && <span className="font-normal text-ink-muted"> · {detailOf(o)}</span>}</p>
                  <p className="font-mono text-micro text-ink-muted">{describeWindow(o, kind)}</p>
                  {state === 'failed' && 'error' in o && <p className="text-micro text-pink-600">{o.error}</p>}
                </div>
                {state && <span className={{ scheduled: 'chip-blue', on_air: 'chip-clean', ended: 'chip-neutral', failed: 'chip-pink' }[state]}>
                  {{ scheduled: 'Scheduled', on_air: 'On air', ended: 'Ended', failed: 'Failed' }[state]}</span>}
                {state !== 'ended' && (
                  <button type="button" className="btn-quiet" title="Edit" aria-label={`Edit ${overlayLabel(o.type)}`} disabled={busy}
                    onClick={() => {
                      setError('')
                      const t = types.data?.types.find((x) => x.key === o.type)
                      setDraft({ ...o, options: { ...(t?.options ?? {}), ...o.options } })
                    }}><IconEdit size={15} /></button>
                )}
                <button type="button" className="btn-quiet" title="Remove" aria-label={`Remove ${overlayLabel(o.type)}`} disabled={busy}
                  onClick={() => { void apply(value.filter((x) => x.id !== o.id)); if (draft?.id === o.id) setDraft(null) }}>
                  <IconTrash size={15} /></button>
              </li>
            )
          })}
        </ul>
      )}

      {types.isLoading && <Spinner size={14} label="Loading" />}
      {types.isError && <InlineAlert tone="error">The overlay types could not be loaded.</InlineAlert>}
      {types.data && !editing && (
        <div className="flex flex-wrap items-end gap-4">
          <SelectInput className="w-64" label={value.length ? 'Add another overlay' : 'Add an overlay'} value={draft?.type ?? ''}
            options={[{ value: '', label: 'Choose a type' },
              ...types.data.types.map((t) => ({ value: t.key, label: t.group === 'layout' ? `${t.label} (resizes the video)` : t.label }))]}
            onChange={(v) => { const t = types.data.types.find((x) => x.key === v); if (t) begin(t); else setDraft(null) }} />
          {spec && <Diagram type={spec.key} />}
          {spec && <p className="max-w-xs pb-2 text-[11px] leading-4 text-ink-faint">{spec.description}</p>}
        </div>
      )}

      {draft && spec && (
        <DraftForm key={draft.id} kind={kind} spec={spec} draft={draft} setDraft={setDraft} length={length} running={running} busy={busy}
          smallest={smallest} editing={!!editing} others={value.filter((o) => !('state' in o) || o.state !== 'ended')}
          onCancel={() => { setDraft(null); setError('') }}
          onApply={async (o) => {
            const list = editing ? value.map((x) => (x.id === o.id ? o : x)) : [...value, o]
            if (await apply(list)) setDraft(null)
          }} />
      )}
      {error && <InlineAlert tone="error">{error}</InlineAlert>}
    </div>
  )
}

function detailOf(o: Overlay): string {
  const s = String(o.options.text || o.options.title || o.options.url || '')
  return s.length > 48 ? `${s.slice(0, 48)}…` : s
}

function Diagram({ type }: { type: string }) {
  const d = DIAGRAM[type]
  if (!d) return null
  const at = ([x, y, w, h]: number[]) => ({ left: `${x}%`, top: `${y}%`, width: `${w}%`, height: `${h}%` })
  return (
    <span aria-hidden className={cx('relative mb-1 block h-[45px] w-20 shrink-0 overflow-hidden rounded border border-surface-lineStrong', d.behind ? 'bg-violet-300' : 'bg-surface-lineStrong')}>
      <span className="absolute bg-surface-lineStrong" style={at(d.video)} />
      {d.art?.map((a, i) => <span key={i} className="absolute rounded-[1px] bg-violet-500" style={at(a)} />)}
    </span>
  )
}

function DraftForm({ kind, spec, draft, setDraft, others, length, running, busy, smallest, editing, onCancel, onApply }: {
  kind: OverlayKind
  spec: OverlayType
  draft: Overlay
  setDraft: (o: Overlay) => void
  others: Overlay[]
  length: number | null
  running: boolean
  busy: boolean
  smallest?: number
  editing: boolean
  onCancel: () => void
  onApply: (o: Overlay) => void
}) {
  const set = (patch: Partial<Overlay>) => setDraft({ ...draft, ...patch })
  const setOpt = (k: string, v: OverlayOption) => setDraft({ ...draft, options: { ...draft.options, [k]: v } })
  const o = draft.options

  // --- when ---
  const soon = () => { const d = new Date(Date.now() + 120_000); d.setSeconds(0, 0); return d }
  const local = (v: Overlay['start'], d: Date) => toLocalField(typeof v === 'string' ? new Date(v) : d)
  const [when, setWhen] = useState<'in' | 'at'>(running && !editing ? 'in' : 'at')
  const [from, setFrom] = useState(() => kind === 'vod' ? (draft.start !== null ? formatHms(Number(draft.start)) : '00:00:00') : local(draft.start, soon()))
  const [to, setTo] = useState(() => kind === 'vod'
    ? (draft.end !== null ? formatHms(Number(draft.end)) : formatHms(Math.min(10, length ?? 10)))
    : local(draft.end, new Date(soon().getTime() + 30_000)))
  const [inS, setInS] = useState(20)
  const [forS, setForS] = useState(30)
  const timed = (): Pick<Overlay, 'start' | 'end'> => {
    if (draft.all_time) return { start: null, end: null }
    if (kind === 'vod') return { start: parseHms(from) ?? NaN, end: parseHms(to) ?? NaN }
    if (running && when === 'in') {
      const t = Date.now() + inS * 1000
      return { start: new Date(t).toISOString(), end: new Date(t + forS * 1000).toISOString() }
    }
    const iso = (v: string) => { const d = new Date(v); return Number.isNaN(d.getTime()) ? 'x' : d.toISOString() }
    return { start: editing && draft.start && iso(from) === iso(toLocalField(new Date(String(draft.start)))) ? draft.start : iso(from), end: iso(to) }
  }
  const current = { ...draft, ...timed() }
  const problem = overlayProblem(current, others, kind, length)
    || (running && when === 'in' && !draft.all_time && !(inS >= 16) ? 'Start at least 16 seconds from now' : '')

  const small = smallest !== undefined && smallest <= 240 && ['qr', 'ticker', 'lower_third', 'clock'].includes(draft.type)
  const pct = (k: string, label: string, lo: number, hi: number) => (
    <NumberInput label={label} value={Math.round(Number(o[k]) * 100)} min={lo * 100} max={hi * 100} step={1}
      onChange={(n) => setOpt(k, (Number.isNaN(n) ? 0 : n) / 100)} />
  )
  const corner = <SelectInput label="Corner" value={String(o.corner)} options={CORNERS} onChange={(v) => setOpt('corner', v)} />
  const anim = (
    <SelectInput label="Animation" value={String(o.animation)} onChange={(v) => setOpt('animation', v)}
      options={kind === 'live' ? [{ value: o.animation === 'fade' ? 'fade' : 'slide', label: 'Slide' }, { value: 'none', label: 'None' }]
        : [{ value: 'fade', label: 'Fade' }, { value: 'slide', label: 'Slide' }, { value: 'none', label: 'None' }]} />
  )
  const [lo, hi] = spec.size_range ?? [0.02, 0.4]

  return (
    <div className="space-y-4 rounded-tile border border-surface-line bg-surface-raised p-4">
      <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_minmax(0,320px)]">
        <div className="space-y-4">
          <p className="text-small font-semibold text-ink">{editing ? 'Edit' : 'New'} {spec.label}</p>

          {draft.type === 'lower_third' && (
            <FieldGrid cols={2}>
              <TextInput label="Headline" required value={String(o.title)} placeholder="e.g. Live: City Marathon" onChange={(v) => setOpt('title', v.slice(0, 80))} />
              <TextInput label="Second line" value={String(o.subtitle)} onChange={(v) => setOpt('subtitle', v.slice(0, 100))} />
              {anim}
            </FieldGrid>
          )}
          {draft.type === 'ticker' && (
            <>
              <TextArea label="Ticker text" required rows={2} value={String(o.text)} placeholder="Text that moves along the bar" onChange={(v) => setOpt('text', v.replace(/\n/g, ' ').slice(0, 400))} />
              <FieldGrid cols={3}>
                <NumberInput label="Speed (px/s at 1080p)" value={Number(o.speed)} min={20} max={600} step={10} onChange={(n) => setOpt('speed', Number.isNaN(n) ? 140 : n)} />
              </FieldGrid>
            </>
          )}
          {draft.type === 'qr' && (
            <TextInput label="Link" mono value={String(o.url)} placeholder="https://" hint="The code is made from this link, unless you add your own image"
              onChange={(v) => setOpt('url', v.trim())} />
          )}
          {draft.type === 'clock' && (
            <FieldGrid cols={3}>
              <SelectInput label="Shows" value={String(o.mode)} options={[{ value: 'clock', label: 'Time of day' }, { value: 'countdown', label: 'Countdown' }]}
                onChange={(v) => setDraft({ ...draft, options: { ...o, mode: v, target: null } })} />
              {o.mode === 'clock' && kind === 'vod' && (
                <TextInput label="Time at the start of the video" mono value={String(o.clock_start)} placeholder="HH:MM" onChange={(v) => setOpt('clock_start', v)} />
              )}
              {o.mode === 'countdown' && (kind === 'live'
                ? <LocalTime label={`Counts down to (${TZ})`} value={o.target ? toLocalField(new Date(String(o.target))) : ''}
                    onChange={(v) => { const d = new Date(v); setOpt('target', Number.isNaN(d.getTime()) ? null : d.toISOString()) }} />
                : <CountdownTarget value={o.target} onChange={(n) => setOpt('target', n)} />)}
            </FieldGrid>
          )}

          <ArtPicker spec={spec} value={draft.asset_id} onChange={(id) => set({ asset_id: id })} type={draft.type} />

          {(draft.type === 'logo' || draft.type === 'qr' || draft.type === 'clock') && (
            <FieldGrid cols={4}>
              {corner}
              {pct('size', 'Height (%)', lo, hi)}
              {draft.type === 'logo' && pct('opacity', 'Opacity (%)', 0.05, 1)}
              {draft.type !== 'clock' && anim}
            </FieldGrid>
          )}

          <div className="space-y-3 border-t border-surface-line pt-4">
            <CheckboxField label="All time" description={kind === 'vod' ? 'From the first to the last frame' : 'For as long as the channel runs'}
              checked={draft.all_time} onChange={(v) => set({ all_time: v })} />
            {!draft.all_time && kind === 'vod' && (
              <FieldGrid cols={3}>
                <TextInput label="From" mono value={from} placeholder="HH:MM:SS" onChange={setFrom} />
                <TextInput label="To" mono value={to} placeholder="HH:MM:SS" onChange={setTo} />
                <p className="self-end pb-2 text-[11px] text-ink-faint">
                  {length !== null ? `Video length ${formatHms(length)}` : 'Validate the input to check the times against its length'}
                </p>
              </FieldGrid>
            )}
            {!draft.all_time && kind === 'live' && (
              <>
                {running && (
                  <SegmentedControl ariaLabel="When" value={when} onChange={setWhen}
                    options={[{ value: 'in', label: 'In a moment' }, { value: 'at', label: 'At a time' }]} />
                )}
                {running && when === 'in' ? (
                  <FieldGrid cols={3}>
                    <NumberInput label="Starts in (s)" value={Number.isNaN(inS) ? '' : inS} min={16} onChange={setInS} />
                    <NumberInput label="Stays for (s)" value={Number.isNaN(forS) ? '' : forS} min={2} onChange={setForS} />
                  </FieldGrid>
                ) : (
                  <FieldGrid cols={3}>
                    <LocalTime label="From" value={from} onChange={setFrom} />
                    <LocalTime label="To" value={to} onChange={setTo} />
                    <p className="self-end pb-2 text-[11px] text-ink-faint">Your time zone: {TZ}</p>
                  </FieldGrid>
                )}
              </>
            )}
          </div>
        </div>
        <Preview overlay={draft} kind={kind} />
      </div>
      {small && <p className="text-[11px] text-ink-faint">Hard to read in your {smallest}p rendition.</p>}
      <div className="flex flex-wrap items-center gap-3">
        <button type="button" className="btn-primary" disabled={!!problem || busy} onClick={() => onApply({ ...draft, ...timed() })}>
          {busy ? <Spinner size={14} label="Applying" /> : null}
          {editing ? 'Save changes' : 'Apply'}
        </button>
        <button type="button" className="btn-ghost" onClick={onCancel}>Cancel</button>
        {problem && <p className="text-small text-ink-muted">{problem}</p>}
      </div>
    </div>
  )
}

function LocalTime({ label, value, onChange }: { label: string; value: string; onChange: (v: string) => void }) {
  return (
    <label className="block">
      <span className="field-label">{label}</span>
      <input type="datetime-local" step={1} className="input tabular" value={value} onChange={(e) => onChange(e.target.value)} />
    </label>
  )
}

function CountdownTarget({ value, onChange }: { value: OverlayOption; onChange: (n: number | null) => void }) {
  const [text, setText] = useState(value === null ? '' : formatHms(Number(value)))
  return (
    <TextInput label="Reaches zero at" mono value={text} placeholder="When it leaves"
      onChange={(v) => { setText(v); onChange(v.trim() ? parseHms(v) : null) }} />
  )
}

function ArtPicker({ spec, type, value, onChange }: {
  spec: OverlayType
  type: string
  value: string | null
  onChange: (id: string | null) => void
}) {
  const [from, setFrom] = useState<'builtin' | 'upload' | 'url'>(value ? 'upload' : 'builtin')
  const [url, setUrl] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const file = useRef<HTMLInputElement>(null)
  const add = async (work: () => Promise<{ id: string }>) => {
    setBusy(true)
    setError('')
    try {
      onChange((await work()).id)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }
  const needs = { frame_window: '16:9 PNG, 1920x1080, with a transparent area for the video', frame: '16:9 image, 1920x1080', free: 'PNG with transparency works best' }[spec.art]
  return (
    <div className="space-y-2">
      <p className="field-label">Image</p>
      <SegmentedControl ariaLabel="Image" value={from}
        onChange={(v) => { setFrom(v); setError(''); if (v === 'builtin') onChange(null) }}
        options={[{ value: 'builtin', label: type === 'qr' ? 'From the link' : 'Built-in' }, { value: 'upload', label: 'Upload' }, { value: 'url', label: 'Image URL' }]} />
      {from === 'upload' && (
        <div className="flex flex-wrap items-center gap-3">
          <input ref={file} type="file" accept="image/png,image/jpeg,image/webp" className="hidden" aria-label="Image file"
            onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ''; if (f) void add(() => api.uploadOverlayImage(type, f)) }} />
          <button type="button" className="btn-ghost btn-sm" disabled={busy} onClick={() => file.current?.click()}>
            {busy ? <Spinner size={14} label="Uploading" /> : <IconUpload size={14} />} {value ? 'Replace image' : 'Choose image'}
          </button>
        </div>
      )}
      {from === 'url' && (
        <div className="flex items-start gap-2">
          <input className="input-mono flex-1" aria-label="Image URL" placeholder="https://cdn.example.com/overlay.png" value={url} onChange={(e) => setUrl(e.target.value)} />
          <button type="button" className="btn-ghost" disabled={busy || !url.trim()} onClick={() => void add(() => api.addOverlayImageUrl(type, url.trim()))}>
            {busy ? <Spinner size={14} label="Adding" /> : null} Use
          </button>
        </div>
      )}
      {from !== 'builtin' && (value
        ? <img src={assetUrl({ type, asset_id: value })} alt="Overlay image" className="h-14 rounded border border-surface-line bg-black object-contain" />
        : <p className="text-[11px] text-ink-faint">{needs}. Up to 10 MB. The built-in image is used until you add one.</p>)}
      {error && <p className="text-small text-pink-600">{error}</p>}
    </div>
  )
}

/** A still of the finished look, made by the server with the graph the job will use. */
function Preview({ overlay, kind }: { overlay: Overlay; kind: OverlayKind }) {
  const body = useMemo(() => JSON.stringify({ kind, overlay: { type: overlay.type, asset_id: overlay.asset_id, options: overlay.options } }),
    [kind, overlay.type, overlay.asset_id, overlay.options])
  const [src, setSrc] = useState<string | null>(null)
  const [note, setNote] = useState('')
  useEffect(() => {
    let gone = false
    let url: string | null = null
    const timer = window.setTimeout(() => {
      api.overlayPreview(body).then((blob) => {
        if (gone) return
        url = URL.createObjectURL(blob)
        setSrc(url)
        setNote('')
      }).catch((e) => { if (!gone) { setSrc(null); setNote((e as Error).message) } })
    }, 500)
    return () => {
      gone = true
      window.clearTimeout(timer)
      if (url) URL.revokeObjectURL(url)
    }
  }, [body])
  return (
    <div>
      <p className="field-label">Preview</p>
      <div className="flex items-center justify-center overflow-hidden rounded-tile border border-surface-line bg-surface-sunken" style={{ aspectRatio: '16 / 9' }}>
        {src ? <img src={src} alt="Overlay preview" className="h-full w-full object-contain" />
          : <p className="px-3 text-center text-micro text-ink-muted">{note || 'Loading preview'}</p>}
      </div>
    </div>
  )
}
