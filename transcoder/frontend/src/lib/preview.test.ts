import { describe, expect, it } from 'vitest'
import { previewState } from './preview'

describe('previewState', () => {
  it('shows the frame with no overlay while fresh', () => {
    expect(previewState({ hasFrame: true, age: 1.5, error: null, expired: false })).toMatchObject({ overlay: null, dim: false })
  })
  it('flags a stalled input', () => {
    const s = previewState({ hasFrame: true, age: 42, error: null, expired: false })
    expect(s.overlay).toBe('No signal (last frame 42 s ago)')
    expect(s.dim).toBe(true)
  })
  it('waits for the first frame', () => {
    expect(previewState({ hasFrame: false, age: null, error: 'Waiting for the first frame', expired: false }).overlay)
      .toBe('Waiting for the first frame')
  })
  it('pauses after the polling cap', () => {
    expect(previewState({ hasFrame: true, age: 1, error: null, expired: true }).caption).toMatch(/paused/)
  })
})
