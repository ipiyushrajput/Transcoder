import { describe, expect, it } from 'vitest'
import { AD_DEFAULTS, adMarkersFrom, adMarkersProblems, describeAdMarkers, formatAssetPairs, parseAssetPairs } from './adMarkers'

describe('adMarkersFrom', () => {
  it('fills defaults and drops unknown values', () => {
    const a = adMarkersFrom({ input: 'passthrough', styles: ['cue', 'bogus'], insertion: { enabled: true, interval: 120 } })
    expect(a.input).toBe('passthrough')
    expect(a.styles).toEqual(['cue'])
    expect(a.insertion.interval).toBe(120)
    expect(a.insertion.duration).toBe(AD_DEFAULTS.insertion.duration)
  })
  it('defaults for nothing stored', () => {
    expect(adMarkersFrom(null)).toEqual(AD_DEFAULTS)
  })
})

describe('adMarkersProblems', () => {
  it('flags a break longer than its interval', () => {
    const a = adMarkersFrom({ insertion: { enabled: true, interval: 30, duration: 30 } })
    expect(adMarkersProblems(a)).toContain('Break duration must be shorter than the interval')
  })
  it('needs a tag style when inserting', () => {
    const a = adMarkersFrom({ styles: [], insertion: { enabled: true, interval: 60, duration: 10 } })
    expect(adMarkersProblems(a)).toContain('Pick at least one ad marker tag style')
  })
  it('is quiet for the defaults', () => {
    expect(adMarkersProblems(AD_DEFAULTS)).toEqual([])
  })
})

describe('asset pairs', () => {
  it('round-trips', () => {
    const o = parseAssetPairs('CAID=123, GENRE=CV,bad, =x')
    expect(o).toEqual({ CAID: '123', GENRE: 'CV' })
    expect(formatAssetPairs(o)).toBe('CAID=123, GENRE=CV')
  })
})

describe('describeAdMarkers', () => {
  it('summarises', () => {
    expect(describeAdMarkers({ input: 'passthrough', insertion: { enabled: true, interval: 300, duration: 60 } }))
      .toBe('Input markers passed through · 60 s break every 300 s')
  })
})
