import { describe, expect, it, vi } from 'vitest'
import { guardUnsaved, jobTypeParam, leaveForJobs } from './nav'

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
    expect(assign).toHaveBeenCalledWith(expect.stringMatching(/\/jobs\?type=live&new=abc$/))
    expect(unload()).toBe(false)          // no "Leave site?" after a successful start
    remove()
  })
})

it('reads the Jobs tab from the address', () => {
  expect(['?type=live&new=a', '?type=LIVE', '?type=vod', '', '?type=x'].map(jobTypeParam)).toEqual(['LIVE', 'LIVE', 'VOD', 'VOD', 'VOD'])
})
