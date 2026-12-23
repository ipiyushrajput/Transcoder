import { describe, expect, it } from 'vitest'
import { CAPTION_DEFAULTS } from './captions'
import { chooseViewersGet, SUBTITLE_DEFAULTS, subtitlesFrom, subtitlesProblem, viewersGet } from './subtitles'

const tracks = { subtitles: [{ language: 'es', name: 'Spanish', default: false }, { language: 'en', name: 'English', default: true }], captions: [] }

describe('what viewers get', () => {
  it('reads and sets both settings', () => {
    expect(viewersGet(CAPTION_DEFAULTS, SUBTITLE_DEFAULTS)).toBe('cc')
    for (const get of ['cc', 'subtitles', 'both', 'none'] as const) {
      expect(viewersGet(...chooseViewersGet(get, CAPTION_DEFAULTS, SUBTITLE_DEFAULTS))).toBe(get)
    }
  })
  it("starts from the input's own track", () => {
    const [cc, sub] = chooseViewersGet('subtitles', CAPTION_DEFAULTS, SUBTITLE_DEFAULTS, tracks)
    expect(cc.mode).toBe('off')
    expect(sub).toMatchObject({ mode: 'input', language: 'en', name: 'English' })
    expect(chooseViewersGet('subtitles', CAPTION_DEFAULTS, SUBTITLE_DEFAULTS, { subtitles: [], captions: [] })[1].mode).toBe('captions')
  })
  it('keeps what was set when going from one to both', () => {
    const sub = { ...SUBTITLE_DEFAULTS, mode: 'captions' as const, language: 'fr' }
    expect(chooseViewersGet('both', { ...CAPTION_DEFAULTS, mode: 'off' }, sub)).toEqual([{ ...CAPTION_DEFAULTS, mode: 'auto' }, sub])
  })
})

it('checks the subtitle settings', () => {
  const sub = { ...SUBTITLE_DEFAULTS, mode: 'input' as const }
  expect(subtitlesProblem(SUBTITLE_DEFAULTS, '', 'SRT')).toBe('')
  expect(subtitlesProblem(sub, 'https://o/m.m3u8', 'HLS', tracks)).toBe('')
  expect(subtitlesProblem(sub, 'srt://h:1', 'SRT')).toMatch('Only an HLS input')
  expect(subtitlesProblem(sub, 'https://o/m.m3u8', 'HLS', { subtitles: [], captions: [] })).toMatch('no subtitle track')
  expect(subtitlesProblem({ ...sub, language: 'English' }, 'https://o/m.m3u8', 'HLS')).toMatch('language')
  expect(subtitlesFrom({ mode: 'captions', language: 'es' })).toEqual({ ...SUBTITLE_DEFAULTS, mode: 'captions', language: 'es' })
  expect(subtitlesFrom(undefined)).toEqual(SUBTITLE_DEFAULTS)
})
