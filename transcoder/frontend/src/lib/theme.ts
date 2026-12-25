/**
 * Light / dark theme. The choice is kept per browser (localStorage); with none saved, the
 * system setting is followed. index.html applies it before the first paint, so pages never
 * flash light on a dark choice. Dark mode is the `dark` class on <html> (see theme/index.css).
 */
export type Theme = 'light' | 'dark'

export const THEME_KEY = 'transcoder-theme'

export function storedTheme(storage: Pick<Storage, 'getItem'> | null = safeStorage()): Theme | null {
  try {
    const v = storage?.getItem(THEME_KEY)
    return v === 'light' || v === 'dark' ? v : null
  } catch {
    return null
  }
}

export function currentTheme(): Theme {
  return document.documentElement.classList.contains('dark') ? 'dark' : 'light'
}

export function applyTheme(theme: Theme, save = true): void {
  const root = document.documentElement
  // Switch in one frame: without this every element would fade its colours separately.
  root.classList.add('theme-switching')
  root.classList.toggle('dark', theme === 'dark')
  window.setTimeout(() => root.classList.remove('theme-switching'), 50)
  if (save) {
    try {
      safeStorage()?.setItem(THEME_KEY, theme)
    } catch {
      /* private window or blocked storage: the choice lasts for this page only */
    }
  }
  window.dispatchEvent(new CustomEvent('transcoder-theme', { detail: theme }))
}

function safeStorage(): Storage | null {
  try {
    return window.localStorage
  } catch {
    return null
  }
}
