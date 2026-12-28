/**
 * The page header.
 *
 * Persistent context: what this screen is and what state it is in. Actions sit on the right
 * so the eye travels title → state → action.
 */

import type { ReactNode } from 'react'
import { cx } from '../ui'
import { IconArrowLeft } from '../ui/icons'
import { ThemeToggle } from '../ThemeToggle'

export function PageHeader({
  title,
  subtitle,
  status,
  actions,
  back,
}: {
  title: ReactNode
  subtitle?: ReactNode
  status?: ReactNode
  actions?: ReactNode
  /** The page this one was opened from. */
  back?: { href: string; label: string }
}) {
  return (
    <header className="sticky top-0 z-20 border-b border-surface-line bg-surface">
      <div className="relative flex flex-wrap items-center gap-x-4 gap-y-2 py-3.5 pl-4 pr-16 sm:px-6 sm:py-4">
        <div className="min-w-0 flex-1 basis-52">
          {back && (
            <a href={back.href} className="mb-0.5 inline-flex items-center gap-1 text-small font-semibold text-brand-600 hover:underline">
              <IconArrowLeft size={13} />
              {back.label}
            </a>
          )}
          <h1 className="truncate text-page text-ink">{title}</h1>
          {subtitle && <p className="mt-0.5 truncate text-small text-ink-muted">{subtitle}</p>}
        </div>
        {/* The action group wraps onto its own line rather than pushing the page sideways. */}
        <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto sm:justify-end sm:gap-3">
          {actions}
          {status}
        </div>
        <div className="absolute right-4 top-3.5 sm:static">
          <ThemeToggle />
        </div>
      </div>
    </header>
  )
}

export function PageBody({
  children,
  className,
}: {
  children: ReactNode
  className?: string
}) {
  return <div className={cx('space-y-4 px-4 py-4 sm:px-6 sm:py-5', className)}>{children}</div>
}
