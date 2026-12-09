/**
 * Form controls for the Transcoder, in Signal Clarity style.
 *
 * Built only from the shared classes (`.input`, `.input-mono`, `.field-label`, the brand
 * tokens) so they sit beside StreamLens's own primitives without a second visual language.
 * Native elements throughout: they are accessible, keyboard-complete and fast.
 */

import { useId, type ReactNode } from 'react'
import { cx } from './index'
import { IconChevronDown } from './icons'

interface BaseProps {
  label: string
  hint?: ReactNode
  error?: string
  required?: boolean
  className?: string
}

function FieldShell({
  id,
  label,
  hint,
  error,
  required,
  className,
  children,
}: BaseProps & { id: string; children: ReactNode }) {
  return (
    <div className={className}>
      <label className="field-label" htmlFor={id}>
        {label}
        {required && <span className="ml-0.5 text-pink-500">*</span>}
      </label>
      {children}
      {error ? (
        <p className="mt-1 text-micro text-pink-600">{error}</p>
      ) : (
        hint && <p className="mt-1 text-[11px] leading-4 text-ink-faint">{hint}</p>
      )}
    </div>
  )
}

export function TextInput({
  value,
  onChange,
  placeholder,
  mono,
  type = 'text',
  disabled,
  autoComplete,
  ...base
}: BaseProps & {
  value: string
  onChange: (value: string) => void
  placeholder?: string
  /** Monospace for machine values: URLs, paths, ids. */
  mono?: boolean
  type?: 'text' | 'password' | 'url'
  disabled?: boolean
  autoComplete?: string
}) {
  const id = useId()
  return (
    <FieldShell id={id} {...base}>
      <input
        id={id}
        type={type}
        className={cx(mono ? 'input-mono' : 'input', base.error && 'border-pink-300')}
        value={value}
        placeholder={placeholder}
        disabled={disabled}
        autoComplete={autoComplete}
        aria-invalid={!!base.error}
        onChange={(e) => onChange(e.target.value)}
      />
    </FieldShell>
  )
}

export function NumberInput({
  value,
  onChange,
  min,
  max,
  step,
  disabled,
  ...base
}: BaseProps & {
  value: number | ''
  onChange: (value: number) => void
  min?: number
  max?: number
  step?: number
  disabled?: boolean
}) {
  const id = useId()
  return (
    <FieldShell id={id} {...base}>
      <input
        id={id}
        type="number"
        className={cx('input tabular', base.error && 'border-pink-300')}
        value={value}
        min={min}
        max={max}
        step={step}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value === '' ? NaN : Number(e.target.value))}
      />
    </FieldShell>
  )
}

export interface Option<T extends string | number> {
  value: T
  label: string
  disabled?: boolean
}

export function SelectInput<T extends string | number>({
  value,
  onChange,
  options,
  disabled,
  ...base
}: BaseProps & {
  value: T
  onChange: (value: T) => void
  options: Option<T>[]
  disabled?: boolean
}) {
  const id = useId()
  const numeric = typeof value === 'number'
  return (
    <FieldShell id={id} {...base}>
      <div className="relative">
        <select
          id={id}
          className="input appearance-none pr-9"
          value={String(value)}
          disabled={disabled}
          onChange={(e) => onChange((numeric ? Number(e.target.value) : e.target.value) as T)}
        >
          {options.map((o) => (
            <option key={String(o.value)} value={String(o.value)} disabled={o.disabled}>
              {o.label}
            </option>
          ))}
        </select>
        <span className="pointer-events-none absolute inset-y-0 right-3 flex items-center text-ink-muted">
          <IconChevronDown size={15} />
        </span>
      </div>
    </FieldShell>
  )
}

export function TextArea({
  value,
  onChange,
  placeholder,
  rows = 6,
  ...base
}: BaseProps & {
  value: string
  onChange: (value: string) => void
  placeholder?: string
  rows?: number
}) {
  const id = useId()
  return (
    <FieldShell id={id} {...base}>
      <textarea
        id={id}
        className="input-mono manifest-pane"
        rows={rows}
        value={value}
        placeholder={placeholder}
        spellCheck={false}
        onChange={(e) => onChange(e.target.value)}
      />
    </FieldShell>
  )
}

/** A labelled checkbox with an explanatory line, for options that need a sentence. */
export function CheckboxField({
  checked,
  onChange,
  label,
  description,
  disabled,
}: {
  checked: boolean
  onChange: (checked: boolean) => void
  label: string
  description?: ReactNode
  disabled?: boolean
}) {
  const id = useId()
  return (
    <label htmlFor={id} className="flex cursor-pointer items-start gap-3">
      <input
        id={id}
        type="checkbox"
        className="mt-0.5 h-4 w-4 shrink-0 cursor-pointer rounded border-surface-lineStrong accent-brand-600"
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
      />
      <span>
        <span className="block text-small font-semibold text-ink">{label}</span>
        {description && <span className="mt-0.5 block text-[11px] leading-4 text-ink-faint">{description}</span>}
      </span>
    </label>
  )
}

/** An on/off switch for a section-level option (e.g. enabling ESAM). */
export function Toggle({
  checked,
  onChange,
  label,
}: {
  checked: boolean
  onChange: (checked: boolean) => void
  label: string
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      onClick={() => onChange(!checked)}
      className="inline-flex items-center gap-2 text-small font-semibold text-ink"
    >
      <span
        className={cx(
          'relative inline-flex h-5 w-9 items-center rounded-pill transition-colors duration-150',
          checked ? 'bg-brand-600' : 'bg-surface-lineStrong',
        )}
      >
        <span
          className={cx(
            'inline-block h-4 w-4 rounded-full bg-white shadow-card transition-transform duration-150',
            checked ? 'translate-x-[18px]' : 'translate-x-0.5',
          )}
        />
      </span>
      {label}
    </button>
  )
}

/** Responsive grid for fields: one column on phones, `cols` from md up. */
export function FieldGrid({ cols = 3, children }: { cols?: 2 | 3 | 4; children: ReactNode }) {
  const md = { 2: 'md:grid-cols-2', 3: 'md:grid-cols-3', 4: 'md:grid-cols-4' }[cols]
  return <div className={cx('grid grid-cols-1 gap-4', md)}>{children}</div>
}

/** A small titled group inside a card, separated by a divider. */
export function SubSection({
  title,
  actions,
  children,
}: {
  title: string
  actions?: ReactNode
  children: ReactNode
}) {
  return (
    <div className="border-t border-surface-line pt-4">
      <div className="mb-3 flex items-center justify-between gap-3">
        <p className="label">{title}</p>
        {actions}
      </div>
      {children}
    </div>
  )
}
