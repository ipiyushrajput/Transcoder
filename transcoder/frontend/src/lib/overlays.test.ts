import { describe, expect, it } from 'vitest'
import { describeWindow, formatHms, outputLength, overlayProblem, overlaysFrom, parseHms, toLocalField, type Overlay } from './overlays'

const o = (p: Partial<Overlay> = {}): Overlay => ({
  id: 'a', type: 'logo', asset_id: null, all_time: false, start: 5, end: 20, options: {}, ...p,
})

describe('overlay times', () => {
  it('reads and writes times', () => {
    expect(['90', '1:30', '00:01:30', '1:00:00'].map(parseHms)).toEqual([90, 90, 90, 3600])
    expect(['', 'abc', '1:75', '1:2:3:4', '-5'].map(parseHms)).toEqual([null, null, null, null, null])
    expect([0, 65, 3661, 12.5].map(formatHms)).toEqual(['00:00:00', '00:01:05', '01:01:01', '00:00:12.5'])
    expect(toLocalField(new Date(2026, 11, 5, 7, 8, 9))).toBe('2026-12-05T07:08:09')
  })
  it('knows the output length, clips included', () => {
    expect(outputLength(60, [], 25)).toBe(60)
    expect(outputLength(undefined, [], 25)).toBeNull()
    expect(outputLength(60, [{ start_timecode: '00:00:10:00', end_timecode: '00:00:20:00' }, { start_timecode: '00:00:30:00', end_timecode: '00:00:35:05' }], 25)).toBeCloseTo(15.2)
  })
  it('describes a window', () => {
    expect(describeWindow(o(), 'vod')).toBe('00:00:05 to 00:00:20')
    expect(describeWindow(o({ all_time: true }), 'live')).toBe('All time')
  })
})

describe('overlayProblem', () => {
  it('checks VOD times against the video', () => {
    expect(overlayProblem(o(), [], 'vod', 60)).toBe('')
    expect(overlayProblem(o({ end: 70 }), [], 'vod', 60)).toMatch('ends at 00:01:00')
    expect(overlayProblem(o({ end: 5 }), [], 'vod', 60)).toMatch('after the start')
    expect(overlayProblem(o({ start: NaN }), [], 'vod', 60)).toMatch('All time')
    expect(overlayProblem(o({ all_time: true, start: null, end: null }), [], 'vod', 60)).toBe('')
  })
  it('keeps two layouts apart but lets graphics stack', () => {
    const lband = o({ id: 'l', type: 'lband' })
    expect(overlayProblem(o({ type: 'pip', start: 10, end: 30 }), [lband], 'vod', 60)).toMatch('L-band')
    expect(overlayProblem(o({ type: 'pip', start: 20, end: 30 }), [lband], 'vod', 60)).toBe('')
    expect(overlayProblem(o(), [lband], 'vod', 60)).toBe('')
    expect(overlayProblem(o({ id: 'l', type: 'lband' }), [lband], 'vod', 60)).toBe('')
  })
  it('needs a gap on live and refuses the past', () => {
    const at = (s: number) => new Date(1_800_000_000_000 + s * 1000).toISOString()
    const a = o({ id: 'l', type: 'lband', start: at(20), end: at(30) })
    expect(overlayProblem(o({ type: 'pip', start: at(35), end: at(50) }), [a], 'live', null, 1_800_000_000)).toMatch('Leave 15 s')
    expect(overlayProblem(o({ start: at(-30), end: at(-5) }), [], 'live', null, 1_800_000_000)).toMatch('passed')
  })
  it('needs text where the overlay is text', () => {
    expect(overlayProblem(o({ type: 'ticker' }), [], 'vod', 60)).toMatch('ticker text')
    expect(overlayProblem(o({ type: 'qr', options: { url: 'https://x.y' } }), [], 'vod', 60)).toBe('')
  })
})

it('reads stored overlays', () => {
  expect(overlaysFrom([{ id: 'x', type: 'logo', all_time: true }, { type: 'nope' }, null])).toEqual([
    { id: 'x', type: 'logo', asset_id: null, all_time: true, start: null, end: null, options: {} }])
  expect(overlaysFrom(undefined)).toEqual([])
})
