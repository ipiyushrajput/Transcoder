/**
 * AV1 encoder metadata shared by the VOD and Live ladders.
 *
 * AV1 is a royalty-free codec succeeding AVC/HEVC. FFmpeg has three software AV1 encoders;
 * the user picks the library that fits the job. Only the ones this server's FFmpeg was built
 * with are offered (GET /api/av1-encoders).
 */

import type { Av1Info } from '../api/types'

export interface Av1Library {
  value: string
  label: string
  hint: string
  max: number
  default: number
}

export const AV1_LIBRARIES: Av1Library[] = [
  {
    value: 'libsvtav1',
    label: 'SVT-AV1 (libsvtav1)',
    hint: 'Fastest — best speed/quality balance. Recommended default for VOD and live streaming. Speed preset 0 (slowest/best) → 13 (fastest).',
    max: 13,
    default: 8,
  },
  {
    value: 'libaom-av1',
    label: 'libaom-av1 (reference)',
    hint: 'Highest quality but slowest. Choose when encode time is not a constraint (archival / premium VOD). cpu-used 0 (slowest/best) → 8 (fastest).',
    max: 8,
    default: 5,
  },
  {
    value: 'librav1e',
    label: 'rav1e (librav1e)',
    hint: 'Lowest memory footprint (~1/4 of SVT-AV1). Good for memory-constrained hosts. Speed 0 (slowest/best) → 10 (fastest).',
    max: 10,
    default: 6,
  },
]

export const AV1_ENCODERS = AV1_LIBRARIES.map((l) => l.value)

export const isAv1 = (codec: string | undefined | null): boolean =>
  !!codec && AV1_ENCODERS.includes(codec)

export const av1Meta = (codec: string | undefined | null): Av1Library =>
  AV1_LIBRARIES.find((l) => l.value === codec) ?? AV1_LIBRARIES[0]

/** Clamp a preset into the valid range for the chosen library. */
export const clampAv1Preset = (codec: string, preset: unknown): number => {
  const meta = av1Meta(codec)
  const n = Number(preset)
  const p = preset === null || preset === undefined || preset === '' || !Number.isFinite(n) ? meta.default : n
  return Math.max(0, Math.min(meta.max, p))
}

/** The library list filtered to what the server supports; null = detection unavailable → all. */
export const availableAv1Libraries = (available: string[] | null | undefined): Av1Library[] =>
  available == null ? AV1_LIBRARIES : AV1_LIBRARIES.filter((l) => available.includes(l.value))

/** The encoder to select when the user picks "AV1". */
export const pickAv1Default = (info: Av1Info | null | undefined): string | null => {
  if (!info || info.available == null) return 'libsvtav1'
  if (info.default && info.available.includes(info.default)) return info.default
  return info.available[0] ?? null
}
