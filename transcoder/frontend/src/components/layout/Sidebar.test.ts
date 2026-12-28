import { describe, expect, it } from 'vitest'
import { NAV, RAIL_STORAGE_KEY, readRailPreference } from './Sidebar'
import { formUrl, pageUrl, readParam } from '../../lib/nav'

describe('navigation rail', () => {
  it('has VOD and Live, in that order', () => {
    expect(NAV.map((n) => n.label)).toEqual(['VOD', 'Live'])
  })
  it('remembers the collapsed choice', () => {
    const store = new Map([[RAIL_STORAGE_KEY, '1']])
    expect(readRailPreference({ getItem: (k: string) => store.get(k) ?? null })).toBe(true)
    expect(readRailPreference({ getItem: () => '0' })).toBe(false)
  })
  it('survives a browser that refuses storage', () => {
    expect(readRailPreference({ getItem: () => { throw new Error('denied') } })).toBe(false)
  })
  it('builds real page URLs and reads Clone / Edit / new from them', () => {
    expect(formUrl('vod', { clone: 'abc-1' })).toMatch(/\/vod\/new\?clone=abc-1$/)
    expect(pageUrl('live')).toMatch(/\/live$/)
    expect(readParam('?edit=0e13f1be-fa51', 'edit')).toBe('0e13f1be-fa51')
    expect(readParam('?edit=<script>', 'edit')).toBeNull()
    expect(readParam('', 'clone')).toBeNull()
  })
})
