import { afterEach, describe, expect, it } from 'vitest'
import { applyTheme, currentTheme, storedTheme, THEME_KEY } from './theme'

describe('theme', () => {
  afterEach(() => {
    document.documentElement.classList.remove('dark')
    localStorage.clear()
  })
  it('switches the class on <html> and remembers the choice', () => {
    applyTheme('dark')
    expect(currentTheme()).toBe('dark')
    expect(localStorage.getItem(THEME_KEY)).toBe('dark')
    applyTheme('light')
    expect(document.documentElement.classList.contains('dark')).toBe(false)
    expect(storedTheme()).toBe('light')
  })
  it('ignores unknown stored values and broken storage', () => {
    expect(storedTheme({ getItem: () => 'purple' })).toBeNull()
    expect(storedTheme({ getItem: () => { throw new Error('blocked') } })).toBeNull()
  })
})
