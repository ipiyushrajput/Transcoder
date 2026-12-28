/**
 * Job status → chip. Colour follows the Signal Clarity palette and is never the only
 * signal: every chip also carries the status word.
 */

import type { JobStatus, JobType } from '../api/types'

export const STATUS_CHIP: Record<JobStatus, string> = {
  RUNNING: 'chip-blue',
  COMPLETED: 'chip-clean',
  FAILED: 'chip-pink',
  STOPPED: 'chip-violet',
  PENDING: 'chip-neutral',
  CANCELLED: 'chip-violet',
}

/** What the status column says: a VOD job makes progress to an end, a live channel runs. */
export function statusLabel(status: JobStatus, type: JobType): string {
  if (status === 'RUNNING') return type === 'LIVE' ? 'Running' : 'In progress'
  if (status === 'PENDING') return type === 'LIVE' ? 'Starting' : 'Queued'
  return status.charAt(0) + status.slice(1).toLowerCase()
}

/** The statuses a job of each type can be filtered by. */
export const STATUSES: Record<JobType, JobStatus[]> = {
  VOD: ['RUNNING', 'PENDING', 'COMPLETED', 'FAILED', 'CANCELLED'],
  LIVE: ['RUNNING', 'PENDING', 'STOPPED', 'COMPLETED', 'FAILED'],
}

/** VOD pipeline stage → words for the progress column (AI-Transcoder's stage names). */
export const STAGE_LABEL: Record<string, string> = {
  QUEUED: 'queued',
  FETCHING_INPUT: 'fetching input',
  PROBING: 'probing',
  ANALYZING_AUDIO: 'measuring loudness',
  TRANSCODING: 'encoding',
  MERGING: 'merging clips',
  PACKAGING_HLS: 'packaging',
  SUBTITLES: 'subtitles',
  MANIFEST: 'master playlist',
  AD_MARKERS: 'ad markers',
  THUMBNAILS: 'thumbnails',
  VALIDATING_OUTPUT: 'validating',
  UPLOADING: 'uploading',
  CLEANUP: 'finishing',
  DONE: 'done',
  VALIDATION: 'checking the request',
  INTERRUPTED: 'interrupted by a restart',
}

export function stageLabel(stage: string | null | undefined): string {
  if (!stage) return ''
  return STAGE_LABEL[stage] ?? stage.toLowerCase().replace(/_/g, ' ')
}
