/**
 * Running channel: start or end an ad break now. The break begins (or ends) on the next output
 * segment in every rendition. Status is read when the panel opens and after each action, not
 * polled.
 */
import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { api } from '../api/client'
import { InlineAlert, Spinner } from './ui'
import { NumberInput } from './ui/forms'

export function LiveAdControls({ channelId }: { channelId: string }) {
  const status = useQuery({ queryKey: ['live-status', channelId], queryFn: () => api.liveStatus(channelId) })
  const [duration, setDuration] = useState<number>(60)
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<{ tone: 'info' | 'error'; text: string } | null>(null)
  const ad = status.data?.ad_markers
  if (status.isLoading) return <Spinner size={14} label="Loading" />
  if (!ad) return null

  const act = async (action: 'out' | 'in') => {
    setBusy(true)
    setNote(null)
    try {
      const r = await api.liveCue(channelId, action, action === 'out' && duration > 0 ? duration : undefined)
      setNote({ tone: 'info', text: r.message })
      await status.refetch()
    } catch (e) {
      setNote({ tone: 'error', text: (e as Error).message })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-2">
      <p className="text-small text-ink">
        {ad.in_break
          ? `In an ad break (event ${ad.break?.event_id}${ad.break?.duration ? `, ${ad.break.duration} s` : ''})`
          : 'Not in an ad break'}
        {ad.next_scheduled_in_s != null && !ad.in_break && (
          <span className="text-ink-muted"> · next scheduled break in about {Math.round(ad.next_scheduled_in_s)} s</span>
        )}
      </p>
      <div className="flex flex-wrap items-end gap-3">
        <div className="w-40">
          <NumberInput label="Break length (s)" value={duration} min={0} max={3600} hint="0 = until ended"
            onChange={(n) => setDuration(Number.isNaN(n) ? 0 : n)} />
        </div>
        <button type="button" className="btn-primary btn-sm" disabled={busy || ad.in_break} onClick={() => void act('out')}>
          Insert ad break now
        </button>
        <button type="button" className="btn-ghost btn-sm" disabled={busy || !ad.in_break} onClick={() => void act('in')}>
          End break now
        </button>
      </div>
      {note && <InlineAlert tone={note.tone}>{note.text}</InlineAlert>}
    </div>
  )
}
