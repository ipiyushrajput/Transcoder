import { describe, expect, it } from 'vitest'
import type { Variant } from '../api/types'
import { VOD_DEFAULT_VARIANT, cleanVariant } from './prefill'
import { describeFps, describeGop, isSourceResolution, sourceInfoFromProbe, variantProblem } from './variant'

const v = (o: Partial<Variant>): Variant => ({ ...VOD_DEFAULT_VARIANT, ...o })

describe('follow source', () => {
  it('keeps "source" literally through cleanVariant (Clone keeps following)', () => {
    const c = cleanVariant(v({ resolution: 'source', width: null, height: null, framerate: 'source' }))
    expect(isSourceResolution(c)).toBe(true)
    expect(c.framerate).toBe('source')
    expect(c.width).toBeNull()
  })

  it('reads a stored rung whose width is "source"', () => {
    const c = cleanVariant({ ...VOD_DEFAULT_VARIANT, width: 'source' as unknown as number })
    expect(c.resolution).toBe('source')
  })

  it('describes follow-source values', () => {
    expect(describeFps('source')).toBe('Source')
    expect(describeFps('half')).toBe('½ source')
    expect(describeGop('source', 6)).toBe('6 s (segment)')
    expect(describeGop(2, 6)).toBe('2 s')
  })
})

describe('variantProblem', () => {
  it('accepts the defaults', () => expect(variantProblem(v({}))).toBe(''))
  it('rejects odd custom sizes', () => expect(variantProblem(v({ width: 1281 }))).toMatch(/even/))
  it('accepts a source resolution without width/height', () =>
    expect(variantProblem(v({ resolution: 'source', width: null, height: null }))).toBe(''))
  it('checks custom frame rates', () => {
    expect(variantProblem(v({ framerate: '30000/1001' }))).toBe('')
    expect(variantProblem(v({ framerate: 'fast' }))).toMatch(/Frame rate/)
    expect(variantProblem(v({ framerate: '500' }))).toMatch(/0 and 120/)
  })
  it('needs a CRF and a cap in capped CRF mode', () => {
    expect(variantProblem(v({ rate_control: 'crf', crf: null }))).toMatch(/CRF/)
    expect(variantProblem(v({ rate_control: 'crf', crf: 26, maxrate: 3_000_000 }))).toBe('')
  })
  it('matches the 10-bit profile rule', () => {
    expect(variantProblem(v({ video_format: 'yuv420p10le', profile: 'main' }))).toMatch(/High 10/)
    expect(variantProblem(v({ video_format: 'yuv420p10le', profile: 'auto' }))).toBe('')
  })
})

describe('sourceInfoFromProbe', () => {
  it('turns a rational frame rate into fps', () => {
    const s = sourceInfoFromProbe({ video: [{ width: 1920, height: 1080, fps: '30000/1001', pix_fmt: 'yuv420p' }] })
    expect(s).toMatchObject({ width: 1920, height: 1080, fps: '29.97', pixFmt: 'yuv420p' })
  })
})
