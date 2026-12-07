/**
 * A numbered form section that folds away.
 *
 * Each step of a job (input, output, video & audio, ad signaling) is one of these. The
 * header is a real button with aria-expanded, so the chevron works from the keyboard and
 * reads correctly to a screen reader. Folding keeps the content mounted (hidden), so typed
 * values survive collapsing and expanding.
 */

import { useState, type ReactNode } from 'react'
import { cx } from './ui'
import { IconChevronDown } from './ui/icons'

export function CollapsibleCard({
  step,
  title,
  subtitle,
  status,
  defaultOpen = true,
  children,
}: {
  step?: number
  title: string
  subtitle?: ReactNode
  /** A chip or short state shown on the right, visible even when folded. */
  status?: ReactNode
  defaultOpen?: boolean
  children: ReactNode
}) {
  const [open, setOpen] = useState(defaultOpen)
  return (
    <section className="card">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="flex w-full items-center gap-3 px-5 py-4 text-left"
      >
        {step !== undefined && (
          <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-brand-600 text-micro font-semibold text-white">
            {step}
          </span>
        )}
        <span className="min-w-0 flex-1">
          <span className="card-title block">{title}</span>
          {subtitle && <span className="card-subtitle mt-0.5 block">{subtitle}</span>}
        </span>
        {status && <span className="shrink-0">{status}</span>}
        <span
          className={cx(
            'shrink-0 text-ink-muted transition-transform duration-150',
            open ? 'rotate-180' : 'rotate-0',
          )}
        >
          <IconChevronDown size={18} />
        </span>
      </button>
      <div className={cx('card-divider space-y-5 px-5 pb-5 pt-4', !open && 'hidden')}>
        {children}
      </div>
    </section>
  )
}
