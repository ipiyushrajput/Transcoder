/**
 * VOD transcoding job: Input, Output, Video & audio and Ad signaling, under a sticky header
 * whose actions start or reset the job. Starting goes straight to the VOD jobs. Everything is checked
 * on the server as well; the checks here only save a round trip.
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { AdvancedSettings } from '../components/AdvancedSettings'
import { OverlaysCard } from '../components/OverlaysCard'
import { outputLength, overlayProblem, overlaysFrom, type Overlay } from '../lib/overlays'
import { advancedFrom, type AdvancedValues } from '../lib/advanced'
import { api } from '../api/client'
import type { EncodeOptions, EsamForm, SourceInfo, Variant, VodExtras, VodInputForm, VodOutputForm } from '../api/types'
import { EncodingOptions } from '../components/EncodingOptions'
import { CollapsibleCard } from '../components/CollapsibleCard'
import { InputUrlField } from '../components/InputUrlField'
import { PageBody, PageHeader } from '../components/layout/PageHeader'
import { VariantLadder } from '../components/VariantLadder'
import { InlineAlert, SegmentedControl, Spinner } from '../components/ui'
import { CheckboxField, FieldGrid, NumberInput, SelectInput, SubSection, TextArea, TextInput, Toggle } from '../components/ui/forms'
import { IconPlay, IconPlus, IconRefresh, IconTrash } from '../components/ui/icons'
import { useAllowedDestinations, useKeepDestinationAllowed } from '../lib/destinations'
import { guardUnsaved, leaveForJobs, pageUrl, readParam } from '../lib/nav'
import {
  buildVodPrefill,
  DEFAULT_ENCODE_OPTIONS,
  DEFAULT_ESAM,
  DEFAULT_VOD_EXTRAS,
  INPUT_PLACEHOLDERS,
  SUBTITLE_LANGUAGES,
  TIMECODE,
  VOD_DEFAULT_INPUT,
  VOD_DEFAULT_OUTPUT,
  VOD_INPUT_TYPES,
  VOD_PRESETS,
} from '../lib/prefill'
import { smallestHeight, sourceInfoFromProbe } from '../lib/variant'

const DEST_LABEL: Record<string, string> = { LOCAL: 'Server directory', S3: 'Amazon S3', MEDIAPACKAGE: 'MediaPackage' }

type Errors = Partial<Record<'channel_name' | 'input_url' | 'variants' | 'esam' | 'segment_length' | 'overlays', string>>

export function VodPage() {
  const [input, setInput] = useState<VodInputForm>(VOD_DEFAULT_INPUT)
  const [output, setOutput] = useState<VodOutputForm>(VOD_DEFAULT_OUTPUT)
  const [variants, setVariants] = useState<Variant[]>([])
  const [esam, setEsam] = useState<EsamForm>(DEFAULT_ESAM)
  const [options, setOptions] = useState<EncodeOptions>(DEFAULT_ENCODE_OPTIONS)
  const [extras, setExtras] = useState<VodExtras>(DEFAULT_VOD_EXTRAS)
  const [advanced, setAdvanced] = useState<AdvancedValues>({})
  const [overlays, setOverlays] = useState<Overlay[]>([])
  const [overlayDraft, setOverlayDraft] = useState(false)
  const [source, setSource] = useState<SourceInfo | null>(null)
  const [errors, setErrors] = useState<Errors>({})
  const [submitError, setSubmitError] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [cloneNote, setCloneNote] = useState('')
  const [loadingClone, setLoadingClone] = useState(false)
  const [saved, setSaved] = useState(false)

  // /transcoder/vod?clone=<job_id>: start from that job's settings.
  useEffect(() => {
    const id = readParam(window.location.search, 'clone')
    if (!id) return
    setLoadingClone(true)
    api.getJob(id)
      .then((job) => {
        const p = buildVodPrefill(job)
        setInput(p.input)
        setOutput(p.output)
        setVariants(p.variants)
        setEsam(p.esam)
        setOptions(p.options)
        setExtras(p.extras)
        setCloneNote(`Copy of ${p.input.channel_name}`)
        const stored = { ...(job.options ?? {}), ...(job.config ?? {}) } as Record<string, unknown>
        const adv = advancedFrom(stored.advanced)
        setAdvanced(adv)
        const ovs = overlaysFrom(stored.overlays)
        setOverlays(ovs)
        baseline.current = JSON.stringify([p.input, p.output, p.variants, p.esam, p.options, p.extras, adv, ovs])
      })
      .catch((e) => setSubmitError((e as Error).message))
      .finally(() => setLoadingClone(false))
  }, [])

  // Unsaved input asks before the page is left.
  const current = JSON.stringify([input, output, variants, esam, options, extras, advanced, overlays])
  const baseline = useRef(current)
  const dirty = !saved && current !== baseline.current
  useEffect(() => guardUnsaved(dirty), [dirty])

  const reset = () => {
    setInput(VOD_DEFAULT_INPUT)
    setOutput(VOD_DEFAULT_OUTPUT)
    setVariants([])
    setEsam(DEFAULT_ESAM)
    setOptions(DEFAULT_ENCODE_OPTIONS)
    setExtras(DEFAULT_VOD_EXTRAS)
    setAdvanced({})
    setOverlays([])
    setSource(null)
    setErrors({})
    setSubmitError('')
    setCloneNote('')
    baseline.current = JSON.stringify([VOD_DEFAULT_INPUT, VOD_DEFAULT_OUTPUT, [], DEFAULT_ESAM,
      DEFAULT_ENCODE_OPTIONS, DEFAULT_VOD_EXTRAS, {}, []])
    window.history.replaceState(null, '', window.location.pathname)
  }

  // Overlay times are on the output: the clips together, or the whole input.
  const length = outputLength(source?.duration, input.clips, Number(source?.fps) || 25)
  const validate = (): boolean => {
    const e: Errors = {}
    if (!input.channel_name.trim()) e.channel_name = 'Channel name is required'
    if (!input.input_url.trim()) e.input_url = 'Input URL is required'
    if (variants.length === 0) e.variants = 'Add at least one rendition'
    if (!(output.segment_length >= 0.5 && output.segment_length <= 60)) e.segment_length = '0.5 to 60 seconds'
    if (esam.esam_enabled && !esam.esam_scc_xml.trim()) e.esam = 'SCC XML is required when ESAM is enabled'
    const late = overlays.map((o) => overlayProblem(o, overlays, 'vod', length)).find(Boolean)
    if (overlayDraft) e.overlays = 'Apply or cancel the overlay you are editing'
    else if (late) e.overlays = `Overlays: ${late}`
    setErrors(e)
    return Object.keys(e).length === 0
  }

  const start = async () => {
    setSubmitError('')
    if (!validate()) return
    setSubmitting(true)
    try {
      const result = await api.startVod({
        name: input.channel_name.trim() || output.master_filename || 'vod-job',
        ...input,
        ...output,
        ...esam,
        ...options,
        ...extras,
        ...(Object.keys(advanced).length ? { advanced } : {}),
        ...(overlays.length ? { overlays } : {}),
        variants,
      })
      setSaved(true)
      leaveForJobs('vod', result.job_id)
    } catch (e) {
      setSubmitError((e as Error).message)
    } finally {
      setSubmitting(false)
    }
  }

  const allowedDest = useAllowedDestinations('vod')
  const setDest = useCallback((d: string) => setOutput((o) => ({ ...o, output_destination: d })), [])
  useKeepDestinationAllowed(allowedDest, output.output_destination, setDest)
  const destOptions = allowedDest.map((d) => ({ value: d, label: DEST_LABEL[d] ?? d }))
  const isHls = output.output_type === 'HLS'
  const isS3 = output.output_destination === 'S3'
  const errorCount = Object.keys(errors).length

  return (
    <>
      <PageHeader
        title="Create VOD job"
        back={{ href: pageUrl('vod'), label: 'VOD jobs' }}
        actions={
          <>
            <button type="button" className="btn-ghost" onClick={reset} disabled={submitting}>
              <IconRefresh size={15} />
              Reset
            </button>
            <button type="button" className="btn-primary" onClick={start} disabled={submitting}>
              {submitting ? <Spinner size={14} label="Starting" /> : <IconPlay size={14} />}
              {submitting ? 'Starting…' : 'Start transcoding'}
            </button>
          </>
        }
      />
      <PageBody>
        {loadingClone && <div className="flex justify-center py-6"><Spinner label="Loading job" /></div>}
        {cloneNote && <InlineAlert tone="info">{cloneNote}</InlineAlert>}
        {errorCount > 0 && (
          <InlineAlert tone="error">
            Fix {errorCount === 1 ? 'one field' : `${errorCount} fields`} before starting: {Object.values(errors).join(' · ')}
          </InlineAlert>
        )}
        {submitError && <InlineAlert tone="error">{submitError}</InlineAlert>}

        <CollapsibleCard step={1} title="Input">
          <FieldGrid cols={3}>
            <TextInput
              className="md:col-span-2"
              label="Channel name"
              required
              value={input.channel_name}
              placeholder="e.g. Samsung-TV-Plus-EN"
              error={errors.channel_name}
              onChange={(v) => setInput({ ...input, channel_name: v })}
            />
            <SelectInput
              label="Input type"
              value={input.input_type}
              options={VOD_INPUT_TYPES}
              onChange={(v) => setInput({ ...input, input_type: v })}
            />
          </FieldGrid>
          <InputUrlField
            value={input.input_url}
            placeholder={INPUT_PLACEHOLDERS[input.input_type]}
            error={errors.input_url}
            validate={api.validateVodInput}
            onProbe={(p) => setSource(sourceInfoFromProbe(p))}
            onChange={(v) => setInput({ ...input, input_url: v })}
          />
          <ClipsEditor clips={input.clips} onChange={(clips) => setInput({ ...input, clips })} />
          <SubSection title="Subtitles (optional)">
            <FieldGrid cols={3}>
              <TextInput
                className="md:col-span-2"
                label="Subtitle URL"
                mono
                value={input.subtitle_url}
                placeholder="https://cdn.example.com/subs.vtt or s3://bucket/subs.vtt"
                onChange={(v) => setInput({ ...input, subtitle_url: v })}
              />
              <SelectInput
                label="Language"
                value={input.subtitle_language}
                options={SUBTITLE_LANGUAGES}
                onChange={(v) => setInput({ ...input, subtitle_language: v })}
              />
            </FieldGrid>
          </SubSection>
        </CollapsibleCard>

        <OverlaysCard step={2} kind="vod" value={overlays} onChange={setOverlays} length={length} onDraft={setOverlayDraft}
          smallest={smallestHeight(variants)}
          onCheckLength={input.input_url.trim() && !input.clips.length ? async () => {
            const found = await api.validateVodInput(input.input_url.trim()).catch((e) => { setSubmitError((e as Error).message); return null })
            setSource(sourceInfoFromProbe(found?.probe))
          } : undefined} />

        <CollapsibleCard step={3} title="Output">
          <FieldGrid cols={2}>
            <div>
              <p className="field-label">Format</p>
              <SegmentedControl
                ariaLabel="Output format"
                value={output.output_type}
                options={[{ value: 'HLS', label: 'HLS' }, { value: 'MP4', label: 'MP4 file' }]}
                onChange={(v) => setOutput({ ...output, output_type: v })}
              />
            </div>
            <div>
              <p className="field-label">Destination</p>
              <SegmentedControl
                ariaLabel="Destination"
                value={output.output_destination}
                options={destOptions}
                onChange={(v) => setOutput({ ...output, output_destination: v })}
              />
            </div>
          </FieldGrid>

          {isS3 ? (
            <FieldGrid cols={3}>
              <TextInput label="S3 bucket" mono value={output.s3_bucket} placeholder="Environment default"
                onChange={(v) => setOutput({ ...output, s3_bucket: v })} />
              <TextInput label="S3 path" mono value={output.s3_path} placeholder="vod/my-title"
                onChange={(v) => setOutput({ ...output, s3_path: v })} />
              <TextInput label="CloudFront domain" mono value={output.s3_cloudfront_domain} placeholder="Environment default"
                onChange={(v) => setOutput({ ...output, s3_cloudfront_domain: v })} />
            </FieldGrid>
          ) : (
            <TextInput
              label="Output directory"
              mono
              value={output.local_path}
              placeholder="my-title"
              hint="Defaults to the channel name"
              onChange={(v) => setOutput({ ...output, local_path: v })}
            />
          )}

          <SubSection title={isHls ? 'HLS packaging' : 'MP4'}>
            {isHls ? (
              <div className="space-y-4">
                <FieldGrid cols={3}>
                  <TextInput label="Master playlist name" mono value={output.master_filename}
                    onChange={(v) => setOutput({ ...output, master_filename: v })} />
                  <NumberInput label="Segment length (s)" value={output.segment_length} min={0.5} max={60} step={0.5}
                    error={errors.segment_length}
                    onChange={(n) => setOutput({ ...output, segment_length: n })} />
                </FieldGrid>
                <CheckboxField
                  checked={extras.scte35_pid_in_pmt}
                  onChange={(v) => setExtras({ ...extras, scte35_pid_in_pmt: v })}
                  label="SCTE-35 PID in PMT"
                />
                {extras.scte35_pid_in_pmt && (
                  <FieldGrid cols={3}>
                    <TextInput label="SCTE-35 PID" mono value={extras.scte35_pid} placeholder="0x1F4"
                      onChange={(v) => setExtras({ ...extras, scte35_pid: v })} />
                  </FieldGrid>
                )}
              </div>
            ) : (
              <FieldGrid cols={3}>
                <TextInput label="File name" mono value={output.master_filename}
                  onChange={(v) => setOutput({ ...output, master_filename: v })} />
              </FieldGrid>
            )}
          </SubSection>

          <SubSection title="Encoder">
            <FieldGrid cols={3}>
              <SelectInput label="Encoder preset" value={output.preset} options={VOD_PRESETS}
                onChange={(v) => setOutput({ ...output, preset: v })} />
            </FieldGrid>
          </SubSection>
        </CollapsibleCard>

        <CollapsibleCard
          step={4}
          title="Video & audio"
          status={<span className={variants.length ? 'chip-blue' : 'chip-neutral'}>{variants.length} rendition{variants.length === 1 ? '' : 's'}</span>}
        >
          <VariantLadder mode="vod" value={variants} onChange={setVariants} error={errors.variants}
            source={source} segmentLength={output.segment_length} />
          <EncodingOptions value={options} onChange={setOptions} source={source}
            extras={extras} onExtrasChange={setExtras} />
        </CollapsibleCard>

        <CollapsibleCard
          step={5}
          title="Ad signaling (ESAM)"
          defaultOpen={esam.esam_enabled}
          status={esam.esam_enabled ? <span className="chip-violet">Enabled</span> : <span className="chip-neutral">Off</span>}
        >
          <Toggle
            checked={esam.esam_enabled}
            label="Insert ESAM ad markers"
            onChange={(v) => setEsam({ ...esam, esam_enabled: v })}
          />
          {esam.esam_enabled ? (
            <div className="space-y-4">
              <TextArea
                label="Signal processing notification (SCC XML)"
                required
                rows={12}
                value={esam.esam_scc_xml}
                error={errors.esam}
                placeholder={'<SignalProcessingNotification …>'}
                onChange={(v) => setEsam({ ...esam, esam_scc_xml: v })}
              />
              <TextArea
                label="Manifest confirm condition (MCC XML)"
                rows={6}
                value={esam.esam_mcc_xml}
                placeholder={'<ManifestConfirmConditionNotification …>'}
                onChange={(v) => setEsam({ ...esam, esam_mcc_xml: v })}
              />
            </div>
          ) : null}
        </CollapsibleCard>

        <AdvancedSettings kind="vod" step={6} value={advanced} onChange={setAdvanced} />
      </PageBody>

    </>
  )
}

function ClipsEditor({
  clips,
  onChange,
}: {
  clips: VodInputForm['clips']
  onChange: (clips: VodInputForm['clips']) => void
}) {
  const [adding, setAdding] = useState(false)
  const [draft, setDraft] = useState({ start_timecode: '', end_timecode: '' })
  const [error, setError] = useState('')

  const add = () => {
    if (!TIMECODE.test(draft.start_timecode)) return setError('Start must be HH:MM:SS:FF')
    if (!TIMECODE.test(draft.end_timecode)) return setError('End must be HH:MM:SS:FF')
    onChange([...clips, { ...draft }])
    setDraft({ start_timecode: '', end_timecode: '' })
    setAdding(false)
    setError('')
  }

  return (
    <SubSection
      title="Clips (optional)"
      actions={
        !adding && (
          <button type="button" className="btn-quiet" onClick={() => setAdding(true)}>
            <IconPlus size={14} />
            Add clip
          </button>
        )
      }
    >
      {clips.length === 0 && !adding && (
        <p className="text-small text-ink-muted">Whole input</p>
      )}
      {clips.length > 0 && (
        <ol className="space-y-1.5">
          {clips.map((c, i) => (
            <li key={i} className="flex items-center gap-3 rounded-tile border border-surface-line bg-surface-raised px-3 py-2">
              <span className="label w-12">Clip {i + 1}</span>
              <span className="flex-1 font-mono text-small text-ink">
                {c.start_timecode} → {c.end_timecode}
              </span>
              <button
                type="button"
                className="btn-quiet text-pink-600 hover:bg-pink-50"
                aria-label={`Remove clip ${i + 1}`}
                onClick={() => onChange(clips.filter((_, idx) => idx !== i))}
              >
                <IconTrash size={14} />
              </button>
            </li>
          ))}
        </ol>
      )}
      {adding && (
        <div className="mt-3 space-y-3 rounded-tile border border-brand-200 bg-surface-raised p-3">
          <FieldGrid cols={2}>
            <TextInput label="Start (HH:MM:SS:FF)" mono value={draft.start_timecode} placeholder="00:01:00:00"
              onChange={(v) => setDraft({ ...draft, start_timecode: v })} />
            <TextInput label="End (HH:MM:SS:FF)" mono value={draft.end_timecode} placeholder="00:05:00:00"
              onChange={(v) => setDraft({ ...draft, end_timecode: v })} />
          </FieldGrid>
          {error && <InlineAlert tone="error">{error}</InlineAlert>}
          <div className="flex justify-end gap-2">
            <button type="button" className="btn-ghost btn-sm" onClick={() => { setAdding(false); setError('') }}>
              Cancel
            </button>
            <button type="button" className="btn-primary btn-sm" onClick={add}>
              Add clip
            </button>
          </div>
        </div>
      )}
    </SubSection>
  )
}

