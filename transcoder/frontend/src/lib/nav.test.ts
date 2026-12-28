import { describe, expect, it, vi } from 'vitest'
import { guardUnsaved, leaveForJobs, resolvePage } from './nav'

function unload(): boolean {
  const e = new Event('beforeunload', { cancelable: true })
  window.dispatchEvent(e)
  return e.defaultPrevented
}

describe('unsaved-changes guard', () => {
  it('asks while a form is dirty, and stops asking once the job was saved', () => {
    const assign = vi.fn()
    Object.defineProperty(window, 'location', { value: { ...window.location, assign }, writable: true })
    const remove = guardUnsaved(true)
    expect(unload()).toBe(true)
    leaveForJobs('live', 'abc')
    expect(assign).toHaveBeenCalledWith(expect.stringMatching(/\/live\?new=abc$/))
    expect(unload()).toBe(false)          // no "Leave site?" after a successful start
    remove()
  })
})

describe('addresses', () => {
  it('names the table or the form of a section', () => {
    expect(resolvePage('/vod')).toEqual({ tab: 'vod', form: false })
    expect(resolvePage('/live/', '?new=abc')).toEqual({ tab: 'live', form: false })
    expect(resolvePage('/vod/new', '?clone=a1')).toEqual({ tab: 'vod', form: true })
    expect(resolvePage('/live/new')).toEqual({ tab: 'live', form: true })
  })
  it('opens VOD first, and keeps old links working', () => {
    expect(['/', '/nothing', '/jobs'].map((p) => resolvePage(p))).toEqual([expect.stringMatching(/\/vod$/), expect.stringMatching(/\/vod$/), expect.stringMatching(/\/vod$/)])
    expect(resolvePage('/jobs', '?type=live&new=a1')).toMatch(/\/live\?new=a1$/)
    expect(resolvePage('/live', '?edit=a1')).toMatch(/\/live\/new\?edit=a1$/)
    expect(resolvePage('/vod', '?clone=a1')).toMatch(/\/vod\/new\?clone=a1$/)
  })
})
