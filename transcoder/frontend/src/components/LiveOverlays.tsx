/** Overlays of a running channel: changes go on air without a restart. */
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client'
import { OverlayEditor } from './OverlayEditor'
import { Spinner } from './ui'

export function LiveOverlays({ channelId, smallest }: { channelId: string; smallest?: number }) {
  const client = useQueryClient()
  const key = ['live-overlays', channelId]
  const list = useQuery({ queryKey: key, queryFn: () => api.getLiveOverlays(channelId), refetchInterval: 5_000 })
  if (list.isLoading) return <Spinner size={14} label="Loading" />
  if (!list.data) return <p className="text-small text-ink-muted">The overlays could not be loaded.</p>
  return (
    <OverlayEditor kind="live" running value={list.data.items} smallest={smallest}
      onApply={async (items) => { client.setQueryData(key, await api.setLiveOverlays(channelId, items)) }} />
  )
}
