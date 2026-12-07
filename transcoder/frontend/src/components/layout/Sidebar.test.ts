import { describe, expect, it } from 'vitest'
import { NAV, RAIL_STORAGE_KEY, readRailPreference } from './Sidebar'
import { tabFromPath } from '../../App'

describe('navigation rail', () => {
  it('has VOD, Live and Jobs, in that order', () => {
    expect(NAV.map((n) => n.label)).toEqual(['VOD', 'Live', 'Jobs'])
  })
  it('remembers the collapsed choice', () => {
    const store = new Map([[RAIL_STORAGE_KEY, '1']])
    expect(readRailPreference({ getItem: (k: string) => store.get(k) ?? null })).toBe(true)
    expect(readRailPreference({ getItem: () => '0' })).toBe(false)
  })
  it('survives a browser that refuses storage', () => {
    expect(readRailPreference({ getItem: () => { throw new Error('denied') } })).toBe(false)
  })
  it('maps URLs (below the base path) to sections', () => {
    expect(tabFromPath('/vod')).toBe('vod')
    expect(tabFromPath('/live')).toBe('live')
    expect(tabFromPath('/jobs')).toBe('jobs')
    expect(tabFromPath('/')).toBeNull()
  })
})
