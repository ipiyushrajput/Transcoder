import { describe, expect, it } from 'vitest'
import { CAPTION_DEFAULTS, captionsFrom, captionsProblem } from './captions'

describe('captions', () => {
  it('defaults', () => {
    expect(captionsFrom(undefined)).toEqual(CAPTION_DEFAULTS)
    expect(captionsFrom({ mode: 'off', language: 'es' })).toMatchObject({ mode: 'off', language: 'es', channel: 'CC1' })
  })
  it('validates like the API', () => {
    expect(captionsProblem(CAPTION_DEFAULTS)).toBe('')
    expect(captionsProblem({ ...CAPTION_DEFAULTS, language: 'English' })).toMatch(/language/)
    expect(captionsProblem({ ...CAPTION_DEFAULTS, mode: 'off', language: 'x' })).toBe('')
  })
})
