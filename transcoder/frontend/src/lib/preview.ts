/** Live input preview: polling cadence and what the panel says. */

export const PREVIEW_INTERVAL_MS = 2_000
export const PREVIEW_MAX_MS = 15 * 60_000
/** A frame older than this means the input has stalled (FFmpeg stops rewriting the file). */
export const PREVIEW_STALE_S = 10

export function previewState(p: { hasFrame: boolean; age: number | null; error: string | null; expired: boolean }): {
  overlay: string | null
  caption: string
  dim: boolean
} {
  if (p.expired) {
    return { overlay: p.hasFrame ? null : 'Preview paused', caption: 'Preview paused after 15 minutes', dim: p.hasFrame }
  }
  if (!p.hasFrame) {
    return { overlay: p.error ?? 'Loading preview', caption: 'Input preview, updated every 2 s', dim: false }
  }
  if (p.age !== null && p.age > PREVIEW_STALE_S) {
    return { overlay: `No signal (last frame ${Math.round(p.age)} s ago)`, caption: 'Input preview', dim: true }
  }
  return { overlay: null, caption: 'Input preview, updated every 2 s', dim: false }
}
