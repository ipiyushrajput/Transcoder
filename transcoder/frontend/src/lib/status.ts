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
}

/** What the status column says. A running live channel has no end, so it is "In progress". */
export function statusLabel(status: JobStatus, type: JobType): string {
  if (status === 'RUNNING') return type === 'LIVE' ? 'In progress' : 'Running'
  return status.charAt(0) + status.slice(1).toLowerCase()
}

export const STATUSES: JobStatus[] = ['RUNNING', 'COMPLETED', 'FAILED', 'STOPPED', 'PENDING']
