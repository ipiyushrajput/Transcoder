/** The Overlays step of the VOD and Live forms: closed until it is needed. */
import type { ReactNode } from 'react'
import { useState } from 'react'
import { CollapsibleCard } from './CollapsibleCard'
import { OverlayEditor } from './OverlayEditor'
import { Spinner } from './ui'
import { CheckboxField } from './ui/forms'
import type { Overlay, OverlayKind } from '../lib/overlays'

export function OverlaysCard({ step, kind, value, onChange, length, onCheckLength, disabled, smallest, onAir, onOnAir, onDraft }: {
  step: number
  kind: OverlayKind
  value: Overlay[]
  onChange: (v: Overlay[]) => void
  length?: number | null
  /** VOD: reads the input's length (absent while there is no URL). */
  onCheckLength?: () => Promise<void>
  /** Why overlays cannot be used, e.g. an RTMP re-stream. */
  disabled?: ReactNode
  smallest?: number
  /** Live: keep the overlay slots ready so overlays can be added while running. */
  onAir?: boolean
  onOnAir?: (v: boolean) => void
  onDraft?: (open: boolean) => void
}) {
  const [checking, setChecking] = useState(false)
  const n = value.length
  return (
    <CollapsibleCard step={step} title="Overlays" defaultOpen={false}
      status={<span className={n && !disabled ? 'chip-violet' : 'chip-neutral'}>{disabled ? 'Not available' : n ? `${n} applied` : onAir ? 'Ready' : 'None'}</span>}>
      {disabled ? <p className="text-small text-ink-muted">{disabled}</p> : (
        <>
          {kind === 'vod' && length == null && onCheckLength && (
            <button type="button" className="btn-ghost btn-sm" disabled={checking}
              onClick={async () => { setChecking(true); try { await onCheckLength() } finally { setChecking(false) } }}>
              {checking ? <Spinner size={14} label="Checking" /> : null} Check the video length
            </button>
          )}
          <OverlayEditor kind={kind} value={value} onApply={onChange} length={length} smallest={smallest} onDraft={onDraft} />
          {onOnAir && (
            <div className="border-t border-surface-line pt-4">
              <CheckboxField label="Allow overlays while running" checked={!!onAir || n > 0} disabled={n > 0} onChange={onOnAir}
                description="Add, change and remove overlays from job details without a restart. Uses a little more CPU." />
            </div>
          )}
        </>
      )}
    </CollapsibleCard>
  )
}
