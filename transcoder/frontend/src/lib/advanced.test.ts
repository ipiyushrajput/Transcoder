import { describe, expect, it } from 'vitest'
import { advancedFrom, advancedProblems, changedOnly, describeDefault, type AdvancedField } from './advanced'

const F: AdvancedField[] = [
  { key: 'bframes', group: 'video', label: 'B-frames', type: 'int', min: 0, max: 16, default: 3 },
  { key: 'tune', group: 'video', label: 'Tune', type: 'choice', choices: ['none', 'film'], default: 'none' },
  { key: 'open_gop', group: 'video', label: 'Open GOP', type: 'bool', default: false },
  { key: 'aq_strength', group: 'video', label: 'AQ', type: 'float', min: 0, max: 3, default: null },
  { key: 'audio_language', group: 'audio', label: 'Lang', type: 'text', pattern: '^([a-z]{2,3})?$', default: '' },
]

describe('advanced settings', () => {
  it('sends only what changed', () => {
    expect(changedOnly({ bframes: 3, tune: 'film', open_gop: false, aq_strength: NaN, gone: 1 }, F)).toEqual({ tune: 'film' })
  })
  it('validates like the API', () => {
    expect(advancedProblems({ bframes: 40 }, F)).toEqual(['B-frames: 0 to 16'])
    expect(advancedProblems({ bframes: 2.5 }, F)).toEqual(['B-frames: a whole number'])
    expect(advancedProblems({ audio_language: 'English' }, F)).toEqual(['Lang: not valid'])
    expect(advancedProblems({ bframes: 2, aq_strength: 1.2 }, F)).toEqual([])
  })
  it('reads stored values and describes defaults', () => {
    expect(advancedFrom({ bframes: 1, bad: { x: 1 } })).toEqual({ bframes: 1 })
    expect(advancedFrom(null)).toEqual({})
    expect(describeDefault(F[0])).toBe('Default: 3')
    expect(describeDefault(F[2])).toBe('Default: off')
    expect(describeDefault(F[3])).toBe('Default: not set')
  })
})
