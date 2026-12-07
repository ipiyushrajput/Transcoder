/** Formatting for measurements: durations, bitrates, timestamps. */

export function secsToHMS(totalSecs: number): string {
  const s = Math.max(0, Math.round(totalSecs))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const sec = s % 60
  return [h, m, sec].map((n) => String(n).padStart(2, '0')).join(':')
}

export function formatBitrate(bps: number | null | undefined): string {
  if (!bps || !Number.isFinite(bps)) return '—'
  if (bps >= 1_000_000) return `${(bps / 1_000_000).toFixed(1)} Mbps`
  return `${Math.round(bps / 1000)} kbps`
}

/**
 * The backend stores naive UTC timestamps (datetime.utcnow().isoformat(), no offset). Read
 * them as UTC, not as the browser's local time.
 */
export function parseServerTime(value: string | null | undefined): Date | null {
  if (!value) return null
  const iso = /[zZ]|[+-]\d\d:?\d\d$/.test(value) ? value : `${value}Z`
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? null : d
}

export function formatDateTime(value: string | null | undefined): string {
  const d = parseServerTime(value)
  if (!d) return '—'
  return d.toLocaleString([], {
    year: 'numeric', month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit',
  })
}

export function shortId(id: string | null | undefined): string {
  return (id ?? '').slice(0, 8)
}
