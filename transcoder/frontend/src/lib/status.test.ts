import { describe, expect, it } from 'vitest'
import { formatBitrate, parseServerTime, secsToHMS } from './format'
import { STATUS_CHIP, STATUSES, stageLabel, statusLabel } from './status'
import { availableAv1Libraries, clampAv1Preset, pickAv1Default } from './av1'

describe('status chips', () => {
  it('maps every status to a Signal Clarity chip', () => {
    expect(STATUS_CHIP).toEqual({
      RUNNING: 'chip-blue', COMPLETED: 'chip-clean', FAILED: 'chip-pink',
      STOPPED: 'chip-violet', PENDING: 'chip-neutral', CANCELLED: 'chip-violet',
    })
  })
  it('says Running for a live channel, In progress for VOD', () => {
    expect(statusLabel('RUNNING', 'LIVE')).toBe('Running')
    expect(statusLabel('RUNNING', 'VOD')).toBe('In progress')
    expect(statusLabel('FAILED', 'VOD')).toBe('Failed')
    expect(statusLabel('PENDING', 'VOD')).toBe('Queued')
    expect(statusLabel('CANCELLED', 'VOD')).toBe('Cancelled')
  })
  it('offers each type its own filters', () => {
    expect(STATUSES.VOD.map((s) => statusLabel(s, 'VOD'))).toEqual(['In progress', 'Queued', 'Completed', 'Failed', 'Cancelled'])
    expect(STATUSES.LIVE.map((s) => statusLabel(s, 'LIVE'))).toEqual(['Running', 'Starting', 'Stopped', 'Completed', 'Failed'])
  })
  it('names pipeline stages in words', () => {
    expect(stageLabel('PACKAGING_HLS')).toBe('packaging')
    expect(stageLabel('SOMETHING_NEW')).toBe('something new')
    expect(stageLabel(null)).toBe('')
  })
})

describe('format', () => {
  it('formats durations as HH:MM:SS', () => {
    expect(secsToHMS(0)).toBe('00:00:00')
    expect(secsToHMS(3725)).toBe('01:02:05')
  })
  it('formats bitrates', () => {
    expect(formatBitrate(2_500_000)).toBe('2.5 Mbps')
    expect(formatBitrate(800_000)).toBe('800 kbps')
  })
  it('reads naive server timestamps as UTC', () => {
    expect(parseServerTime('2026-12-07T10:00:00')!.toISOString()).toBe('2026-12-07T10:00:00.000Z')
    expect(parseServerTime(null)).toBeNull()
  })
})

describe('av1', () => {
  it('offers only installed libraries, or all when detection is unavailable', () => {
    expect(availableAv1Libraries(['libaom-av1']).map((l) => l.value)).toEqual(['libaom-av1'])
    expect(availableAv1Libraries(null)).toHaveLength(3)
  })
  it('clamps presets per library', () => {
    expect(clampAv1Preset('libaom-av1', 12)).toBe(8)
    expect(clampAv1Preset('libsvtav1', null)).toBe(8)
  })
  it('defaults to an installed encoder', () => {
    expect(pickAv1Default({ all: [], available: ['libaom-av1'], default: 'libsvtav1' })).toBe('libaom-av1')
  })
})
