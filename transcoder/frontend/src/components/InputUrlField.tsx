/**
 * The input URL field with its Validate button, the result, and what ffprobe found.
 * Shared by VOD and Live. Measured values (codec, size, rate) are machine evidence: mono.
 */

import { useState } from 'react'
import type { ProbeInfo, ValidationResult } from '../api/types'
import { InlineAlert, Spinner } from './ui'
import { TextInput } from './ui/forms'
import { IconPlay } from './ui/icons'

export function InputUrlField({
  value,
  onChange,
  placeholder,
  error,
  validate,
  onProbe,
  onTracks,
}: {
  value: string
  onChange: (value: string) => void
  placeholder?: string
  error?: string
  validate: (url: string) => Promise<ValidationResult>
  /** Receives what ffprobe found (null when it changes or fails), for follow-source hints. */
  onProbe?: (probe: ProbeInfo | null) => void
  /** Subtitle and caption tracks the input lists; null when unknown. */
  onTracks?: (tracks: ValidationResult['tracks']) => void
}) {
  const [checking, setChecking] = useState(false)
  const [result, setResult] = useState<ValidationResult | null>(null)

  const run = async () => {
    if (!value.trim()) return
    setChecking(true)
    setResult(null)
    try {
      const r = await validate(value.trim())
      setResult(r)
      onProbe?.(r.probe ?? null)
      onTracks?.(r.tracks ?? null)
    } catch (e) {
      setResult({ valid: false, message: (e as Error).message })
      onProbe?.(null)
      onTracks?.(null)
    } finally {
      setChecking(false)
    }
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start">
        <TextInput
          className="flex-1"
          label="Input URL"
          required
          mono
          value={value}
          placeholder={placeholder}
          error={error}
          onChange={(v) => {
            onChange(v)
            setResult(null)
            onProbe?.(null)
            onTracks?.(null)
          }}
        />
        <button
          type="button"
          className="btn-ghost sm:mt-[22px]"
          onClick={run}
          disabled={checking || !value.trim()}
        >
          {checking ? <Spinner size={14} label="Checking" /> : <IconPlay size={14} />}
          {checking ? 'Checking…' : 'Validate'}
        </button>
      </div>
      {result && <InlineAlert tone={result.valid ? 'clean' : 'error'}>{result.message}</InlineAlert>}
      {result?.probe && <ProbeSummary info={result.probe} />}
    </div>
  )
}

function ProbeSummary({ info }: { info: ProbeInfo }) {
  const fmt = info.format ?? {}
  const video = info.video?.[0] ?? {}
  const audio = info.audio?.[0] ?? {}
  const fps = video.fps
    ? (() => {
        const [a, b] = video.fps.split('/').map(Number)
        return b ? (a / b).toFixed(2) : video.fps
      })()
    : undefined
  const items: [string, string | undefined][] = [
    ['Container', fmt.container?.split(',')[0]],
    ['Duration', fmt.duration ? `${Math.floor(fmt.duration / 60)}m ${Math.round(fmt.duration % 60)}s` : undefined],
    ['Size', fmt.size_mb ? `${fmt.size_mb} MB` : undefined],
    ['Video', video.codec ? `${video.codec} ${video.width ?? ''}×${video.height ?? ''}` : undefined],
    ['Frame rate', fps ? `${fps} fps` : undefined],
    ['Audio', audio.codec ? `${audio.codec} · ${audio.channels ?? '?'} ch` : undefined],
  ]
  const shown = items.filter(([, v]) => v)
  if (!shown.length) return null
  return (
    <div className="grid grid-cols-2 gap-3 rounded-tile border border-surface-line bg-surface-raised p-3 md:grid-cols-3">
      {shown.map(([label, v]) => (
        <div key={label}>
          <p className="label">{label}</p>
          <p className="mt-0.5 font-mono text-small text-ink">{v}</p>
        </div>
      ))}
    </div>
  )
}
