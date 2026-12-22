/**
 * Input preview of a running live channel: a thumbnail the channel's own FFmpeg rewrites every
 * 2 s (no second connection to the input). Polled only while this panel is on screen and the
 * tab is visible, and for at most 15 minutes, so an open dialog does not keep loading the ALB.
 */
import { useEffect, useRef, useState } from 'react'
import { API_BASE } from '../api/client'
import { IconRefresh } from './ui/icons'
import { previewState, PREVIEW_INTERVAL_MS, PREVIEW_MAX_MS } from '../lib/preview'

export function LivePreview({ channelId, view = 'input' }: { channelId: string; view?: 'input' | 'output' }) {
  const [src, setSrc] = useState<string | null>(null)
  const [age, setAge] = useState<number | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [startedAt, setStartedAt] = useState(() => Date.now())
  const [now, setNow] = useState(() => Date.now())
  const urlRef = useRef<string | null>(null)
  const expired = now - startedAt > PREVIEW_MAX_MS

  useEffect(() => {
    if (expired) return
    let cancelled = false
    const tick = async () => {
      setNow(Date.now())
      if (document.hidden) return
      try {
        const r = await fetch(`${API_BASE}/live/${encodeURIComponent(channelId)}/preview.jpg?view=${view}&t=${Date.now()}`,
          { credentials: 'same-origin', cache: 'no-store' })
        if (!r.ok) {
          if (!cancelled) setError(r.status === 404 ? 'Waiting for the first frame' : `Preview unavailable (HTTP ${r.status})`)
          return
        }
        const blob = await r.blob()
        if (cancelled) return
        const next = URL.createObjectURL(blob)
        if (urlRef.current) URL.revokeObjectURL(urlRef.current)
        urlRef.current = next
        setSrc(next)
        setAge(Number(r.headers.get('X-Preview-Age') ?? 0))
        setError(null)
      } catch {
        if (!cancelled) setError('Preview unavailable')
      }
    }
    void tick()
    const timer = window.setInterval(() => void tick(), PREVIEW_INTERVAL_MS)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [channelId, view, expired, startedAt])

  useEffect(() => () => {
    if (urlRef.current) URL.revokeObjectURL(urlRef.current)
  }, [])

  const state = previewState({ hasFrame: !!src, age, error, expired, view })
  return (
    <div className="space-y-1.5">
      <div className="relative overflow-hidden rounded-tile border border-surface-line bg-black" style={{ aspectRatio: '16 / 9' }}>
        {src && <img src={src} alt={`Live ${view} preview`} className={state.dim ? 'h-full w-full object-contain opacity-40' : 'h-full w-full object-contain'} />}
        {state.overlay && (
          <div className="absolute inset-0 flex items-center justify-center p-3 text-center text-small text-white">
            {state.overlay}
          </div>
        )}
      </div>
      <div className="flex items-center justify-between text-micro text-ink-muted">
        <span>{state.caption}</span>
        {expired && (
          <button type="button" className="btn-ghost btn-sm" onClick={() => { setStartedAt(Date.now()); setNow(Date.now()) }}>
            <IconRefresh size={14} /> Resume preview
          </button>
        )}
      </div>
    </div>
  )
}
