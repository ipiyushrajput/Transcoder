import { describe, expect, it } from 'vitest'

/** UI text carries no em or en dashes (comments may). */
const sources = import.meta.glob(['../**/*.ts', '../**/*.tsx', '!../**/*.test.*'], {
  query: '?raw', import: 'default', eager: true,
}) as Record<string, string>

describe('UI text', () => {
  it('has no em or en dashes outside comments', () => {
    expect(Object.keys(sources).length).toBeGreaterThan(10)
    const offenders: string[] = []
    for (const [file, text] of Object.entries(sources)) {
      text.split('\n').forEach((line, i) => {
        const code = line.trim()
        if (code.startsWith('*') || code.startsWith('//') || code.startsWith('/*')) return
        if (/[—–]/.test(code.replace(/\/\/.*$/, ''))) offenders.push(`${file}:${i + 1}`)
      })
    }
    expect(offenders).toEqual([])
  })
})
