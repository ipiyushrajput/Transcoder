/**
 * Rendition helpers: how follow-source values read in the ladder, and the checks the server
 * also makes (here only to save a round trip). Pure functions, unit-tested in variant.test.ts.
 */

import type { ProbeInfo, SourceInfo, Variant } from '../api/types'

export function isSourceResolution(v: Variant): boolean {
  return v.resolution === 'source' || (v.width as unknown) === 'source' || v.width === null
}

export function describeResolution(v: Variant): string {
  return isSourceResolution(v) ? 'Source' : `${v.width}×${v.height}`
}

export function describeFps(fr: string | number | null | undefined): string {
  const f = fr === null || fr === undefined || fr === '' ? 'source' : String(fr)
  if (f === 'source') return 'Source'
  if (f === 'half') return '½ source'
  return f
}

export function describeGop(g: string | number | null | undefined, segmentLength: number): string {
  if (g === null || g === undefined || g === '' || g === 'source') return `${segmentLength} s (segment)`
  return `${g} s`
}

const RATE = /^(\d+(\.\d+)?)(\/\d+)?$/

/** The first problem with a rendition, or '' when it can be saved. */
export function variantProblem(v: Variant): string {
  if (!isSourceResolution(v)) {
    const w = Number(v.width)
    const h = Number(v.height)
    if (!w || !h) return 'Width and height are required (or choose Follow source).'
    if (w % 2 || h % 2) return 'Width and height must be even numbers.'
    if (w < 16 || h < 16 || w > 7680 || h > 4320) return 'Resolution must be within 16×16 and 7680×4320.'
  }
  const fr = String(v.framerate ?? 'source')
  if (fr !== 'source' && fr !== 'half') {
    if (!RATE.test(fr)) return 'Frame rate must be a number such as 25, 29.97 or 30000/1001.'
    const [a, b] = fr.split('/').map(Number)
    const val = b ? a / b : a
    if (!(val > 0 && val <= 120)) return 'Frame rate must be between 0 and 120 fps.'
  }
  if (v.gop_seconds !== undefined && v.gop_seconds !== null && v.gop_seconds !== 'source') {
    const g = Number(v.gop_seconds)
    if (!(g >= 0.04 && g <= 60)) return 'GOP must be between 0.04 and 60 seconds.'
  }
  const av1 = v.video_codec.startsWith('libsvtav1') || v.video_codec.includes('av1')
  if (v.rate_control === 'crf' && !av1) {
    if (v.crf === null || v.crf === undefined || !(v.crf >= 0 && v.crf <= 51)) return 'CRF must be 0 to 51.'
    if (!(v.maxrate || v.video_bitrate)) return 'Capped CRF needs a max rate.'
  } else if (!v.video_bitrate || v.video_bitrate < 100) {
    return 'Video bitrate is required (at least 100 bps).'
  }
  const ten = (v.video_format ?? '').includes('10')
  const prof = (v.profile ?? 'auto').toLowerCase()
  if (ten && v.video_codec === 'libx264' && !['auto', 'high10'].includes(prof)) return '10-bit H.264 needs profile High 10 (or Auto).'
  if (ten && v.video_codec === 'libx265' && !['auto', 'main10'].includes(prof)) return '10-bit HEVC needs profile Main 10 (or Auto).'
  if (v.extra_params && !/^[A-Za-z0-9_=:.,+\-/]*$/.test(v.extra_params)) {
    return 'Extra params may contain only letters, digits and = : . , + - _ /'
  }
  return ''
}

/** Turn a Validate probe into the hints the form shows next to "Follow source". */
export function sourceInfoFromProbe(p: ProbeInfo | null | undefined): SourceInfo | null {
  if (!p) return null
  const v = p.video?.[0]
  const a = p.audio?.[0]
  let fps: string | undefined
  if (v?.fps) {
    const [n, d] = v.fps.split('/').map(Number)
    const f = d ? n / d : n
    fps = Number.isFinite(f) && f > 0 ? String(Math.round(f * 1000) / 1000) : undefined
  }
  return {
    width: v?.width, height: v?.height, fps, pixFmt: v?.pix_fmt,
    sampleRate: a?.sample_rate ? Number(a.sample_rate) : undefined, channels: a?.channels,
    duration: p.format?.duration,
  }
}

/** Height of the smallest rendition with a fixed size (undefined when none has one). */
export function smallestHeight(variants: { height?: number | null }[]): number | undefined {
  const h = variants.map((v) => Number(v.height)).filter((n) => n > 0)
  return h.length ? Math.min(...h) : undefined
}
