/** The inputs of a running channel: check, switch, add, edit and remove, without a restart. */
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { api } from '../api/client'
import { describeCheck, inputProblem, newInput, type InputCheck, type LiveInput, type LiveInputsStatus } from '../lib/inputs'
import { INPUT_PLACEHOLDERS, LIVE_INPUT_TYPES } from '../lib/prefill'
import { cx, InlineAlert, LiveChip, Spinner } from './ui'
import { CheckboxField, FieldGrid, SelectInput, TextInput } from './ui/forms'
import { IconEdit, IconPlus, IconTrash } from './ui/icons'

export function LiveInputs({ channelId }: { channelId: string }) {
  const client = useQueryClient()
  const key = ['live-inputs', channelId]
  const status = useQuery({
    queryKey: key,
    queryFn: () => api.getLiveInputs(channelId),
    // A switch takes some seconds: follow it closely, else look now and then.
    refetchInterval: (q) => (q.state.data?.switching ? 1500 : 8000),
  })
  const [draft, setDraft] = useState<LiveInput | null>(null)
  const [checks, setChecks] = useState<Record<string, InputCheck | 'busy'>>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const s = status.data
  if (status.isLoading) return <Spinner size={14} label="Loading" />
  if (!s) return <p className="text-small text-ink-muted">The inputs could not be loaded.</p>

  const run = async (work: () => Promise<LiveInputsStatus>): Promise<boolean> => {
    setBusy(true)
    setError('')
    try {
      client.setQueryData(key, await work())
      return true
    } catch (e) {
      setError((e as Error).message)
      return false
    } finally {
      setBusy(false)
    }
  }
  const save = (patch: Partial<Pick<LiveInputsStatus, 'items' | 'default_input' | 'auto_switch'>>) =>
    run(() => api.setLiveInputs(channelId, { inputs: patch.items ?? s.items, default_input: patch.default_input ?? s.default_input, auto_switch: patch.auto_switch ?? s.auto_switch }))
  const check = async (i: LiveInput) => {
    setChecks((c) => ({ ...c, [i.id]: 'busy' }))
    const result = await api.checkLiveInput(i.url, i.type).catch((e): InputCheck => ({ ok: false, message: (e as Error).message }))
    setChecks((c) => ({ ...c, [i.id]: result }))
  }
  const nameOf = (id: string) => s.items.find((i) => i.id === id)?.name ?? 'the input'
  const adding = draft && !s.items.some((i) => i.id === draft.id)
  const problem = draft ? inputProblem(draft, s.items) : ''
  const editor = draft && (
    <div className="space-y-3 rounded-tile border border-surface-line bg-surface-raised p-4">
      <FieldGrid cols={3}>
        <TextInput className="md:col-span-2" label="Input name" value={draft.name} onChange={(v) => setDraft({ ...draft, name: v })} />
        <SelectInput label="Input type" value={draft.type} options={LIVE_INPUT_TYPES} onChange={(v) => setDraft({ ...draft, type: v })} />
      </FieldGrid>
      <TextInput label="Input URL" mono value={draft.url} placeholder={INPUT_PLACEHOLDERS[draft.type]} onChange={(v) => setDraft({ ...draft, url: v })} />
      {!['RTMP', 'SRT'].includes(draft.type) && (
        <CheckboxField checked={draft.loop} onChange={(v) => setDraft({ ...draft, loop: v })} label="Loop input" />
      )}
      <div className="flex flex-wrap items-center gap-3">
        <button type="button" className="btn-primary btn-sm" disabled={busy || !!problem}
          onClick={async () => {
            const items = adding ? [...s.items, draft] : s.items.map((i) => (i.id === draft.id ? draft : i))
            if (await save({ items })) {
              setChecks(({ [draft.id]: _old, ...rest }) => rest)
              setDraft(null)
            }
          }}>{adding ? 'Add input' : 'Save'}</button>
        <button type="button" className="btn-ghost btn-sm" onClick={() => setDraft(null)}>Cancel</button>
        {problem && <p className="text-small text-ink-muted">{problem}</p>}
      </div>
    </div>
  )

  return (
    <div className="space-y-3">
      <ul className="divide-y divide-surface-line rounded-tile border border-surface-line">
        {s.items.map((i) => {
          const active = i.id === s.active
          const coming = s.switching?.input === i.id
          const found = checks[i.id]
          if (draft?.id === i.id) return <li key={i.id} className="p-3">{editor}</li>
          return (
            <li key={i.id} className={cx('space-y-2 px-3 py-2.5', active && 'bg-surface-sunken')}>
              <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                <div className="min-w-0 flex-1 basis-48">
                  <p className="flex flex-wrap items-center gap-2 text-small font-semibold text-ink">
                    {i.name}
                    <span className="chip-neutral">{i.type}</span>
                    {i.id === s.default_input && <span className="chip-violet">Default</span>}
                  </p>
                  <p className="truncate font-mono text-micro text-ink-muted" title={i.url}>{i.url}</p>
                </div>
                {active && <LiveChip label="On air" live />}
                {coming && (
                  <span className="flex items-center gap-2 text-small text-ink-muted">
                    <Spinner size={14} label="Switching" /> Switching
                    {!s.switching!.automatic && (
                      <button type="button" className="btn-ghost btn-sm" disabled={busy}
                        onClick={() => void run(() => api.switchLiveInput(channelId, { cancel: true }))}>Cancel</button>
                    )}
                  </span>
                )}
                {!active && !coming && (
                  <div className="flex items-center gap-1.5">
                    <button type="button" className="btn-ghost btn-sm" disabled={found === 'busy'} onClick={() => void check(i)}>
                      {found === 'busy' ? <Spinner size={14} label="Checking" /> : null} Check
                    </button>
                    <button type="button" className="btn-primary btn-sm" disabled={busy || !!s.switching}
                      onClick={() => void run(() => api.switchLiveInput(channelId, { input: i.id }))}>Switch</button>
                    <button type="button" className="btn-quiet" title="Edit" aria-label={`Edit ${i.name}`} disabled={busy || !!s.switching}
                      onClick={() => { setError(''); setDraft(i) }}><IconEdit size={15} /></button>
                    <button type="button" className="btn-quiet" title="Remove" aria-label={`Remove ${i.name}`} disabled={busy || !!s.switching}
                      onClick={() => void save({
                        items: s.items.filter((x) => x.id !== i.id), default_input: i.id === s.default_input ? s.active : s.default_input,
                      })}><IconTrash size={15} /></button>
                  </div>
                )}
              </div>
              {i.id !== s.default_input && s.items.length > 1 && (
                <button type="button" className="text-micro font-semibold text-brand-600 hover:underline" disabled={busy}
                  onClick={() => void save({ default_input: i.id })}>Make default</button>
              )}
              {found && found !== 'busy' && (found.ok ? (
                <div className="flex items-center gap-3">
                  <img src={found.image} alt={`Picture of ${i.name}`} className="h-20 rounded border border-surface-line bg-black object-contain" />
                  <p className="font-mono text-micro text-ink-soft">{describeCheck(found)}</p>
                </div>
              ) : <p className="text-small text-pink-600">{found.message}</p>)}
            </li>
          )
        })}
      </ul>
      {s.error && !s.switching && (
        <InlineAlert tone="error">{`Could not switch to ${nameOf(s.error.input)}. ${nameOf(s.active)} stays on air. ${s.error.message}`}</InlineAlert>
      )}
      {error && <InlineAlert tone="error">{error}</InlineAlert>}
      {adding ? editor : (
        <div className="flex flex-wrap items-start justify-between gap-3">
          <button type="button" className="btn-ghost btn-sm" disabled={busy || s.items.length >= s.max}
            onClick={() => { setError(''); setDraft(newInput(s.items.map((i) => i.name))) }}><IconPlus size={14} /> Add input</button>
          {s.items.length > 1 && (
            <CheckboxField checked={s.auto_switch} disabled={busy} onChange={(v) => {
                client.setQueryData(key, { ...s, auto_switch: v })         // at once; put right by the answer
                void save({ auto_switch: v }).then((ok) => { if (!ok) void status.refetch() })
              }}
              label="Switch to the next input if this one fails" />
          )}
        </div>
      )}
    </div>
  )
}
