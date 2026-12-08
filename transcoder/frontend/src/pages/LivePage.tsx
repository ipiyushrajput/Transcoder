/**
 * Live transcoding channel.
 *
 * Same three-step layout as VOD. Opened from Jobs with Edit, the form is bound to that
 * channel: saving updates the existing job in place (same job id) and restarts it — it never
 * creates a second job. Clone seeds a new channel instead.
 */

import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { api } from '../api/client'
import type { EncodeOptions, LiveInputForm, LiveOutputForm, LivePrefill, SourceInfo, StartResult, Variant } from '../api/types'
import { EncodingOptions } from '../components/EncodingOptions'
import { CollapsibleCard } from '../components/CollapsibleCard'
import { InputUrlField } from '../components/InputUrlField'
import { PageBody, PageHeader } from '../components/layout/PageHeader'
import { Modal } from '../components/Modal'
import { VariantLadder } from '../components/VariantLadder'
import { InlineAlert, LiveChip, SegmentedControl, Spinner } from '../components/ui'
import { CheckboxField, FieldGrid, NumberInput, SelectInput, SubSection, TextInput } from '../components/ui/forms'
import { IconLive, IconRefresh, IconStop } from '../components/ui/icons'
import { shortId } from '../lib/format'
import { sourceInfoFromProbe } from '../lib/variant'
import {
  DEFAULT_ENCODE_OPTIONS,
  INPUT_PLACEHOLDERS,
  LIVE_DEFAULT_INPUT,
  LIVE_DEFAULT_OUTPUT,
  LIVE_HLS_FLAGS,
  LIVE_INPUT_TYPES,
  LIVE_PRESETS,
} from '../lib/prefill'
import { StartedDetails } from './VodPage'

type Errors = Partial<Record<'channel_name' | 'input_url' | 'variants' | 'rtmp' | 'mediapackage_url' | 'segment_length', string>>

export function LivePage({
  prefill,
  onOpenJobs,
}: {
  prefill: { data: LivePrefill; token: number } | null
  onOpenJobs: () => void
}) {
  const queryClient = useQueryClient()
  const [input, setInput] = useState<LiveInputForm>(LIVE_DEFAULT_INPUT)
  const [output, setOutput] = useState<LiveOutputForm>(LIVE_DEFAULT_OUTPUT)
  const [variants, setVariants] = useState<Variant[]>([])
  const [options, setOptions] = useState<EncodeOptions>(DEFAULT_ENCODE_OPTIONS)
  const [source, setSource] = useState<SourceInfo | null>(null)
  const [errors, setErrors] = useState<Errors>({})
  const [submitError, setSubmitError] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [result, setResult] = useState<(StartResult & { updated?: boolean; id: string }) | null>(null)
  // Edit binds the form to an existing job; null = a new channel.
  const [edit, setEdit] = useState<{ jobId: string; wasRunning: boolean; passwordSet: boolean } | null>(null)
  const [cloneNote, setCloneNote] = useState('')

  useEffect(() => {
    if (!prefill) return
    const p = prefill.data
    setInput(p.input)
    setOutput(p.output)
    setVariants(p.variants)
    setOptions(p.options)
    setSource(null)
    setErrors({})
    setSubmitError('')
    if (p.mode === 'edit' && p.jobId) {
      setEdit({ jobId: p.jobId, wasRunning: p.wasRunning, passwordSet: p.passwordSet })
      setCloneNote('')
    } else {
      setEdit(null)
      setCloneNote(
        `Cloned from “${p.input.channel_name}”. Starting creates a new channel.` +
          (p.passwordSet ? ' Enter the MediaPackage password again — it is never sent back to the browser.' : ''),
      )
    }
  }, [prefill])

  const reset = () => {
    setInput(LIVE_DEFAULT_INPUT)
    setOutput(LIVE_DEFAULT_OUTPUT)
    setVariants([])
    setOptions(DEFAULT_ENCODE_OPTIONS)
    setSource(null)
    setErrors({})
    setSubmitError('')
    setEdit(null)
    setCloneNote('')
  }

  const validate = (): boolean => {
    const e: Errors = {}
    if (!input.channel_name.trim()) e.channel_name = 'Channel name is required'
    if (!input.input_url.trim()) e.input_url = 'Input URL is required'
    if (variants.length === 0) e.variants = 'Add at least one rendition'
    if (output.output_type === 'RTMP' && !output.rtmp_output_url.trim()) e.rtmp = 'RTMP output URL is required'
    if (output.output_type === 'HLS' && output.output_destination === 'MEDIAPACKAGE' && !output.mediapackage_url.trim())
      e.mediapackage_url = 'MediaPackage ingest URL is required'
    if (!(output.segment_length >= 1)) e.segment_length = 'At least 1 second'
    setErrors(e)
    return Object.keys(e).length === 0
  }

  const save = async () => {
    setSubmitError('')
    if (!validate()) return
    setSubmitting(true)
    const payload = {
      name: input.channel_name.trim() || output.master_filename || 'live-channel',
      ...input,
      ...output,
      ...options,
      variants,
    }
    try {
      if (edit) {
        const r = await api.updateLive({ ...payload, channel_id: edit.jobId })
        setResult({ ...r, updated: true, id: edit.jobId })
      } else {
        const r = await api.startLive(payload)
        setResult({ ...r, id: r.channel_id ?? '' })
      }
      setCloneNote('')
      void queryClient.invalidateQueries({ queryKey: ['jobs'] })
    } catch (e) {
      setSubmitError((e as Error).message)
    } finally {
      setSubmitting(false)
    }
  }

  const finish = () => {
    setResult(null)
    reset()
    onOpenJobs()
  }

  const stopFromDialog = async () => {
    if (!result?.id) return
    try {
      await api.stopLive(result.id)
    } finally {
      void queryClient.invalidateQueries({ queryKey: ['jobs'] })
      finish()
    }
  }

  const isHls = output.output_type === 'HLS'
  const dest = output.output_destination
  const continuous = ['RTMP', 'SRT'].includes(input.input_type)
  const errorCount = Object.keys(errors).length
  const actionLabel = edit
    ? edit.wasRunning ? 'Update & restart channel' : 'Update & start channel'
    : 'Start live channel'

  return (
    <>
      <PageHeader
        title={edit ? 'Edit live channel' : 'Live transcoding'}
        subtitle={
          edit ? (
            <>Editing job <span className="font-mono">{shortId(edit.jobId)}</span> — saving updates this job, never a copy</>
          ) : (
            'RTMP, SRT, HLS or file input → multi-bitrate live HLS, RTMP re-stream or MediaPackage'
          )
        }
        status={edit ? <span className="chip-violet">Editing</span> : undefined}
        actions={
          <>
            <button type="button" className="btn-ghost" onClick={reset} disabled={submitting}>
              <IconRefresh size={15} />
              {edit ? 'Cancel edit' : 'Reset'}
            </button>
            <button type="button" className="btn-primary" onClick={save} disabled={submitting}>
              {submitting ? <Spinner size={14} label="Saving" /> : <IconLive size={15} />}
              {submitting ? (edit ? 'Updating…' : 'Starting…') : actionLabel}
            </button>
          </>
        }
      />
      <PageBody>
        {edit && (
          <InlineAlert tone="info">
            {edit.wasRunning
              ? 'This channel is running. Saving stops it, applies these settings to the same job and restarts it — the stream pauses for a moment.'
              : 'Saving applies these settings to the same job and starts it.'}
          </InlineAlert>
        )}
        {cloneNote && <InlineAlert tone="info">{cloneNote}</InlineAlert>}
        {errorCount > 0 && (
          <InlineAlert tone="error">
            Fix {errorCount === 1 ? 'one field' : `${errorCount} fields`} before saving: {Object.values(errors).join(' · ')}
          </InlineAlert>
        )}
        {submitError && <InlineAlert tone="error">{submitError}</InlineAlert>}

        <CollapsibleCard step={1} title="Input" subtitle="The live source">
          <FieldGrid cols={3}>
            <TextInput
              className="md:col-span-2"
              label="Channel name"
              required
              value={input.channel_name}
              placeholder="e.g. Live-News-Channel"
              hint="Identifies the channel in the Jobs list and names its log file."
              error={errors.channel_name}
              onChange={(v) => setInput({ ...input, channel_name: v })}
            />
            <SelectInput
              label="Input type"
              value={input.input_type}
              options={LIVE_INPUT_TYPES}
              onChange={(v) => setInput({ ...input, input_type: v })}
            />
          </FieldGrid>
          <InputUrlField
            value={input.input_url}
            placeholder={INPUT_PLACEHOLDERS[input.input_type]}
            error={errors.input_url}
            validate={api.validateLiveInput}
            onProbe={(p) => setSource(sourceInfoFromProbe(p))}
            onChange={(v) => setInput({ ...input, input_url: v })}
          />
          {input.input_type === 'HLS' && (
            <p className="text-small text-ink-muted">
              An ABR master playlist is resolved to its highest-resolution variant, which is what the encoder reads.
            </p>
          )}
          <div className="space-y-2 border-t border-surface-line pt-4">
            <CheckboxField
              checked={input.loop_input}
              onChange={(v) => setInput({ ...input, loop_input: v })}
              label="Loop input"
              description="Restart the source from the beginning when it ends, so the channel runs indefinitely. Applies to files and HLS VOD playlists."
            />
            {input.loop_input && continuous && (
              <InlineAlert tone="info">
                {input.input_type} is a continuous source and never ends, so looping is not applied.
              </InlineAlert>
            )}
          </div>
          {continuous && (
            <p className="text-small text-ink-muted">
              {input.input_type === 'RTMP'
                ? 'Make sure the encoder is already publishing before starting the channel.'
                : 'SRT needs its UDP port open between this server and the source.'}
            </p>
          )}
        </CollapsibleCard>

        <CollapsibleCard step={2} title="Output" subtitle="Where the channel goes">
          <div>
            <p className="field-label">Format</p>
            <SegmentedControl
              ariaLabel="Output format"
              value={output.output_type}
              options={[{ value: 'HLS', label: 'HLS' }, { value: 'RTMP', label: 'RTMP re-stream' }]}
              onChange={(v) => setOutput({ ...output, output_type: v })}
            />
          </div>

          {!isHls ? (
            <TextInput label="RTMP output URL" required mono value={output.rtmp_output_url}
              placeholder="rtmp://ingest.example.com/live/stream-key" error={errors.rtmp}
              onChange={(v) => setOutput({ ...output, rtmp_output_url: v })} />
          ) : (
            <>
              <div>
                <p className="field-label">Destination</p>
                <SegmentedControl
                  ariaLabel="Destination"
                  value={dest}
                  options={[
                    { value: 'LOCAL', label: 'Server directory' },
                    { value: 'S3', label: 'Amazon S3' },
                    { value: 'MEDIAPACKAGE', label: 'MediaPackage' },
                  ]}
                  onChange={(v) => setOutput({ ...output, output_destination: v })}
                />
              </div>
              {dest === 'S3' && (
                <FieldGrid cols={3}>
                  <TextInput label="S3 bucket" mono value={output.s3_bucket} placeholder="Environment default"
                    hint="Leave empty to use this environment's bucket."
                    onChange={(v) => setOutput({ ...output, s3_bucket: v })} />
                  <TextInput label="S3 path" mono value={output.s3_path} placeholder="live/channel-name"
                    hint="Written under the environment's prefix."
                    onChange={(v) => setOutput({ ...output, s3_path: v })} />
                  <TextInput label="CloudFront domain" mono value={output.s3_cloudfront_domain} placeholder="Environment default"
                    onChange={(v) => setOutput({ ...output, s3_cloudfront_domain: v })} />
                  <p className="text-small text-ink-muted md:col-span-3">
                    Each segment is uploaded the moment it is complete and deleted from the server; only the
                    playlists stay there while the channel runs.
                  </p>
                </FieldGrid>
              )}
              {dest === 'LOCAL' && (
                <TextInput label="Output directory" mono value={output.local_path} placeholder="live/channel-name"
                  hint="On a deployed server this is relative to its output directory; empty uses the channel name."
                  onChange={(v) => setOutput({ ...output, local_path: v })} />
              )}
              {dest === 'MEDIAPACKAGE' && (
                <FieldGrid cols={3}>
                  <TextInput label="Ingest URL" required mono value={output.mediapackage_url}
                    placeholder="https://…mediapackage….amazonaws.com/in/v2/…" error={errors.mediapackage_url}
                    onChange={(v) => setOutput({ ...output, mediapackage_url: v })} />
                  <TextInput label="Ingest username" value={output.mediapackage_user}
                    onChange={(v) => setOutput({ ...output, mediapackage_user: v })} />
                  <TextInput label="Ingest password" type="password" autoComplete="new-password"
                    value={output.mediapackage_password}
                    placeholder={edit?.passwordSet ? '•••••••• (unchanged)' : ''}
                    hint={edit?.passwordSet ? 'Leave blank to keep the stored password.' : undefined}
                    onChange={(v) => setOutput({ ...output, mediapackage_password: v })} />
                  <p className="text-small text-ink-muted md:col-span-3">
                    The channel is pushed straight to this ingest URL (HTTP PUT); nothing is written on the server.
                  </p>
                </FieldGrid>
              )}
              <SubSection title="HLS packaging">
                <FieldGrid cols={4}>
                  <TextInput label="Master playlist name" mono value={output.master_filename} hint="Without .m3u8"
                    onChange={(v) => setOutput({ ...output, master_filename: v })} />
                  <NumberInput label="Segment length (s)" value={output.segment_length} min={1} max={30}
                    error={errors.segment_length}
                    onChange={(n) => setOutput({ ...output, segment_length: n })} />
                  <NumberInput label="Playlist window" value={output.hls_list_size} min={1} hint="Segments listed"
                    onChange={(n) => setOutput({ ...output, hls_list_size: Number.isNaN(n) ? 6 : n })} />
                  <SelectInput label="HLS flags" value={output.hls_flags} options={LIVE_HLS_FLAGS}
                    onChange={(v) => setOutput({ ...output, hls_flags: v })} />
                </FieldGrid>
              </SubSection>
            </>
          )}

          <SubSection title="Encoder">
            <FieldGrid cols={3}>
              <SelectInput label="x264/x265 preset" value={output.preset} options={LIVE_PRESETS}
                hint="Faster presets keep latency and CPU down."
                onChange={(v) => setOutput({ ...output, preset: v })} />
            </FieldGrid>
          </SubSection>
        </CollapsibleCard>

        <CollapsibleCard
          step={3}
          title="Video & audio"
          subtitle="The rendition ladder"
          status={<span className={variants.length ? 'chip-blue' : 'chip-neutral'}>{variants.length} rendition{variants.length === 1 ? '' : 's'}</span>}
        >
          <VariantLadder mode="live" value={variants} onChange={setVariants} error={errors.variants}
            source={source} segmentLength={output.segment_length} />
          <EncodingOptions value={options} onChange={setOptions} source={source} />
        </CollapsibleCard>
      </PageBody>

      <Modal
        open={!!result}
        size="md"
        title={result?.updated ? 'Channel updated' : 'Channel on air'}
        status={<LiveChip label="Live" live />}
        onClose={finish}
        footer={
          <>
            <button type="button" className="btn-accent" onClick={stopFromDialog}>
              <IconStop size={14} />
              Stop channel
            </button>
            <button type="button" className="btn-primary" onClick={finish}>
              View in Jobs
            </button>
          </>
        }
      >
        <StartedDetails idLabel="Channel ID" id={result?.id} playbackUrl={result?.playback_url} />
        <p className="mt-4 text-small text-ink-muted">
          {result?.updated
            ? 'The same job was updated and restarted with the new settings.'
            : 'Segments are produced continuously. Monitor the channel and its logs on the Jobs page.'}
        </p>
      </Modal>
    </>
  )
}
