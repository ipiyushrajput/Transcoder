import { describe, expect, it } from 'vitest'
import { NAV, RAIL_STORAGE_KEY, readRailPreference } from './Sidebar'
import { pageUrl, readParam, tabFromPath } from '../../lib/nav'

describe('navigation rail', () => {
  it('has Jobs, VOD and Live, in that order', () => {
    expect(NAV.map((n) => n.label)).toEqual(['Jobs', 'VOD', 'Live'])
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
  it('builds real page URLs and reads Clone / Edit / new from them', () => {
    expect(pageUrl('vod', { clone: 'abc-1' })).toMatch(/\/vod\?clone=abc-1$/)
    expect(pageUrl('jobs')).toMatch(/\/jobs$/)
    expect(readParam('?edit=0e13f1be-fa51', 'edit')).toBe('0e13f1be-fa51')
    expect(readParam('?edit=<script>', 'edit')).toBeNull()
    expect(readParam('', 'clone')).toBeNull()
  })
})
