/**
 * Light / dark switch, top right of every page. Icon only: a sun in light mode, a moon in dark
 * mode; clicking switches to the other.
 */
import { useEffect, useState } from 'react'
import { applyTheme, currentTheme, type Theme } from '../lib/theme'
import { IconMoon, IconSun } from './ui/icons'

export function ThemeToggle() {
  const [theme, setTheme] = useState<Theme>(() => currentTheme())
  useEffect(() => {
    const sync = () => setTheme(currentTheme())
    window.addEventListener('transcoder-theme', sync)
    return () => window.removeEventListener('transcoder-theme', sync)
  }, [])
  const next: Theme = theme === 'dark' ? 'light' : 'dark'
  const label = next === 'dark' ? 'Switch to dark mode' : 'Switch to light mode'
  return (
    <button
      type="button"
      onClick={() => applyTheme(next)}
      aria-label={label}
      title={label}
      className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-pill border border-surface-line
        bg-surface text-ink-muted transition-colors duration-150 hover:border-surface-lineStrong hover:text-ink"
    >
      {theme === 'dark' ? <IconMoon size={17} /> : <IconSun size={17} />}
    </button>
  )
}
