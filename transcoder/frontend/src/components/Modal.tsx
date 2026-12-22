/**
 * Modal dialog: a white card over a dimmed page.
 *
 * Escape and the backdrop close it, focus moves into it on open and the page behind does
 * not scroll. The header carries the title, an optional state chip and its own actions, the
 * same order as the page header: title → state → action.
 */

import { useEffect, useRef, type ReactNode } from 'react'
import { cx } from './ui'
import { IconClose } from './ui/icons'

export function Modal({
  open,
  title,
  subtitle,
  status,
  actions,
  footer,
  onClose,
  size = 'lg',
  children,
}: {
  open: boolean
  title: ReactNode
  subtitle?: ReactNode
  status?: ReactNode
  actions?: ReactNode
  footer?: ReactNode
  onClose: () => void
  size?: 'md' | 'lg' | 'xl'
  children: ReactNode
}) {
  const panel = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return undefined
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    const previous = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    panel.current?.focus()
    return () => {
      document.removeEventListener('keydown', onKey)
      document.body.style.overflow = previous
    }
  }, [open, onClose])

  if (!open) return null

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-[#0B1020]/40 dark:bg-black/60 px-4 py-10"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <div
        ref={panel}
        role="dialog"
        aria-modal="true"
        tabIndex={-1}
        className={cx(
          'card w-full shadow-pop focus:outline-none',
          { md: 'max-w-xl', lg: 'max-w-3xl', xl: 'max-w-5xl' }[size],
        )}
      >
        <header className="flex flex-wrap items-start gap-3 border-b border-surface-line px-5 py-4">
          <div className="min-w-0 flex-1">
            <h2 className="text-section text-ink">{title}</h2>
            {subtitle && <p className="mt-0.5 truncate text-small text-ink-muted">{subtitle}</p>}
          </div>
          {status}
          {actions}
          <button type="button" className="btn-ghost btn-sm" onClick={onClose} aria-label="Close">
            <IconClose size={15} />
          </button>
        </header>
        <div className="max-h-[70vh] overflow-y-auto px-5 py-4">{children}</div>
        {footer && (
          <footer className="flex flex-wrap items-center justify-end gap-2 border-t border-surface-line px-5 py-3">
            {footer}
          </footer>
        )}
      </div>
    </div>
  )
}
