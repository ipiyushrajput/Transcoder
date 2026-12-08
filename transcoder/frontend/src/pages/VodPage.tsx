/**
 * VOD transcoding job.
 *
 * Four numbered, collapsible steps — Input, Output, Video & Audio, Ad signaling — under a
 * sticky header whose actions start or reset the job. Everything is checked on the server as
 * well; the checks here only save a round trip.
 */

import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { api } from '../api/client'
import type { EsamForm, StartResult, Variant, VodInputForm, VodOutputForm, VodPrefill } from '../api/types'
import { CollapsibleCard } from '../components/CollapsibleCard'
import { InputUrlField } from '../components/InputUrlField'
import { PageBody, PageHeader } from '../components/layout/PageHeader'
import { Modal } from '../components/Modal'
import { VariantLadder } from '../components/VariantLadder'
import { CopyButton, InlineAlert, SegmentedControl, Spinner } from '../components/ui'
import { FieldGrid, NumberInput, SelectInput, SubSection, TextArea, TextInput, Toggle } from '../components/ui/forms'
import { IconPlay, IconPlus, IconRefresh, IconStop, IconTrash } from '../components/ui/icons'
import {
  DEFAULT_ESAM,
  INPUT_PLACEHOLDERS,
  SUBTITLE_LANGUAGES,
  TIMECODE,
  VOD_DEFAULT_INPUT,
  VOD_DEFAULT_OUTPUT,
  VOD_HLS_FLAGS,
  VOD_HLS_PLAYLIST_TYPES,
  VOD_INPUT_TYPES,
  VOD_PRESETS,
} from '../lib/prefill'

type Errors = Partial<Record<'channel_name' | 'input_url' | 'variants' | 'esam' | 'segment_length', string>>

export function VodPage({
  prefill,
  onOpenJobs,
}: {
  prefill: { data: VodPrefill; token: number } | null
  onOpenJobs: () => void
}) {
  const queryClient = useQueryClient()
  const [input, setInput] = useState<VodInputForm>(VOD_DEFAULT_INPUT)
  const [output, setOutput] = useState<VodOutputForm>(VOD_DEFAULT_OUTPUT)
  const [variants, setVariants] = useState<Variant[]>([])
  const [esam, setEsam] = useState<EsamForm>(DEFAULT_ESAM)
  const [errors, setErrors] = useState<Errors>({})
  const [submitError, setSubmitError] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [started, setStarted] = useState<StartResult | null>(null)
  const [cloneNote, setCloneNote] = useState('')

  useEffect(() => {
    if (!prefill) return
    setInput(prefill.data.input)
    setOutput(prefill.data.output)
    setVariants(prefill.data.variants)
    setEsam(prefill.data.esam)
    setErrors({})
    setSubmitError('')
    setCloneNote(`Cloned from “${prefill.data.input.channel_name}”. Starting creates a new job.`)
  }, [prefill])

  const reset = () => {
    setInput(VOD_DEFAULT_INPUT)
    setOutput(VOD_DEFAULT_OUTPUT)
    setVariants([])
    setEsam(DEFAULT_ESAM)
    setErrors({})
    setSubmitError('')
    setCloneNote('')
  }

  const validate = (): boolean => {
    const e: Errors = {}
    if (!input.channel_name.trim()) e.channel_name = 'Channel name is required'
    if (!input.input_url.trim()) e.input_url = 'Input URL is required'
    if (variants.length === 0) e.variants = 'Add at least one rendition'
    if (!(output.segment_length >= 1)) e.segment_length = 'At least 1 second'
    if (esam.esam_enabled && !esam.esam_scc_xml.trim()) e.esam = 'SCC XML is required when ESAM is enabled'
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
        variants,
      })
      setStarted(result)
      setCloneNote('')
      void queryClient.invalidateQueries({ queryKey: ['jobs'] })
    } catch (e) {
      setSubmitError((e as Error).message)
    } finally {
      setSubmitting(false)
    }
  }

  const stopStarted = async () => {
    if (!started?.job_id) return
    try {
      await api.stopVod(started.job_id)
    } finally {
      setStarted(null)
      void queryClient.invalidateQueries({ queryKey: ['jobs'] })
    }
  }

  const isHls = output.output_type === 'HLS'
  const isS3 = output.output_destination === 'S3'
  const errorCount = Object.keys(errors).length

  return (
    <>
      <PageHeader
        title="VOD transcoding"
        subtitle="File or HLS input → multi-bitrate HLS or MP4, with clipping, subtitles and ESAM ad markers"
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
        {cloneNote && <InlineAlert tone="info">{cloneNote}</InlineAlert>}
        {errorCount > 0 && (
          <InlineAlert tone="error">
            Fix {errorCount === 1 ? 'one field' : `${errorCount} fields`} before starting: {Object.values(errors).join(' · ')}
          </InlineAlert>
        )}
        {submitError && <InlineAlert tone="error">{submitError}</InlineAlert>}

        <CollapsibleCard step={1} title="Input" subtitle="What to transcode: source, clips and subtitles">
          <FieldGrid cols={3}>
            <TextInput
              className="md:col-span-2"
              label="Channel name"
              required
              value={input.channel_name}
              placeholder="e.g. Samsung-TV-Plus-EN"
              hint="Identifies the job in the Jobs list and names its log file."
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
            onChange={(v) => setInput({ ...input, input_url: v })}
          />
          <ClipsEditor clips={input.clips} onChange={(clips) => setInput({ ...input, clips })} />
          <SubSection title="Subtitles (optional)">
            <FieldGrid cols={3}>
              <TextInput
                className="md:col-span-2"
                label="Subtitle URL (.srt or .vtt)"
                mono
                value={input.subtitle_url}
                placeholder="https://cdn.example.com/subs.vtt"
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

        <CollapsibleCard step={2} title="Output" subtitle="Format, destination and packaging">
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
                options={[{ value: 'LOCAL', label: 'Server directory' }, { value: 'S3', label: 'Amazon S3' }]}
                onChange={(v) => setOutput({ ...output, output_destination: v })}
              />
            </div>
          </FieldGrid>

          {isS3 ? (
            <FieldGrid cols={3}>
              <TextInput label="S3 bucket" mono value={output.s3_bucket} placeholder="Environment default"
                hint="Leave empty to use this environment's bucket."
                onChange={(v) => setOutput({ ...output, s3_bucket: v })} />
              <TextInput label="S3 path" mono value={output.s3_path} placeholder="vod/my-title"
                hint="Written under the environment's prefix."
                onChange={(v) => setOutput({ ...output, s3_path: v })} />
              <TextInput label="CloudFront domain" mono value={output.s3_cloudfront_domain} placeholder="Environment default"
                onChange={(v) => setOutput({ ...output, s3_cloudfront_domain: v })} />
              <p className="text-small text-ink-muted md:col-span-3">
                The package is built on the server, uploaded once it is complete, then deleted there. If the
                upload fails the job fails — output is never kept on the server.
              </p>
            </FieldGrid>
          ) : (
            <TextInput
              label="Output directory"
              mono
              value={output.local_path}
              placeholder="my-title"
              hint="On a deployed server this is relative to its output directory; empty uses the channel name."
              onChange={(v) => setOutput({ ...output, local_path: v })}
            />
          )}

          <SubSection title={isHls ? 'HLS packaging' : 'MP4'}>
            {isHls ? (
              <FieldGrid cols={4}>
                <TextInput label="Master playlist name" mono value={output.master_filename} hint="Without .m3u8"
                  onChange={(v) => setOutput({ ...output, master_filename: v })} />
                <NumberInput label="Segment length (s)" value={output.segment_length} min={1} max={60}
                  error={errors.segment_length}
                  onChange={(n) => setOutput({ ...output, segment_length: n })} />
                <SelectInput label="Playlist type" value={output.hls_playlist_type} options={VOD_HLS_PLAYLIST_TYPES}
                  onChange={(v) => setOutput({ ...output, hls_playlist_type: v })} />
                <NumberInput label="List size" value={output.hls_list_size} min={0} hint="0 = every segment"
                  onChange={(n) => setOutput({ ...output, hls_list_size: Number.isNaN(n) ? 0 : n })} />
                <SelectInput label="HLS flags" value={output.hls_flags} options={VOD_HLS_FLAGS}
                  onChange={(v) => setOutput({ ...output, hls_flags: v })} />
              </FieldGrid>
            ) : (
              <FieldGrid cols={3}>
                <TextInput label="File name" mono value={output.master_filename} hint="Without .mp4"
                  onChange={(v) => setOutput({ ...output, master_filename: v })} />
              </FieldGrid>
            )}
          </SubSection>

          <SubSection title="Encoder">
            <FieldGrid cols={3}>
              <SelectInput label="x264/x265 preset" value={output.preset} options={VOD_PRESETS}
                hint="Slower = better quality per bit, more CPU. AV1 renditions use their own speed preset."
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
          <VariantLadder mode="vod" value={variants} onChange={setVariants} error={errors.variants} />
        </CollapsibleCard>

        <CollapsibleCard
          step={4}
          title="Ad signaling (ESAM)"
          subtitle="CUE-OUT / CUE-IN markers in the variant playlists"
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
                hint="ResponseSignal NPT points with segmentTypeId 52 (CUE-OUT) and 53 (CUE-IN)."
                placeholder={'<SignalProcessingNotification …>'}
                onChange={(v) => setEsam({ ...esam, esam_scc_xml: v })}
              />
              <TextArea
                label="Manifest confirm condition (MCC XML) — optional"
                rows={6}
                value={esam.esam_mcc_xml}
                hint="Supplies EXT-X-ASSET tags and other manifest changes."
                placeholder={'<ManifestConfirmConditionNotification …>'}
                onChange={(v) => setEsam({ ...esam, esam_mcc_xml: v })}
              />
              <InlineAlert tone="info">
                After FFmpeg finishes, each signal&apos;s NPT time is mapped to its segment on the output
                timeline (clips included) and the CUE markers are written after that segment.
              </InlineAlert>
            </div>
          ) : (
            <p className="text-small text-ink-muted">
              Turn this on to mark ad breaks in the HLS output for dynamic ad insertion.
            </p>
          )}
        </CollapsibleCard>
      </PageBody>

      <Modal
        open={!!started}
        size="md"
        title="VOD job started"
        status={<span className="chip-blue">Running</span>}
        onClose={() => {
          setStarted(null)
          onOpenJobs()
        }}
        footer={
          <>
            <button type="button" className="btn-accent" onClick={stopStarted}>
              <IconStop size={14} />
              Stop job
            </button>
            <button
              type="button"
              className="btn-primary"
              onClick={() => {
                setStarted(null)
                onOpenJobs()
              }}
            >
              View in Jobs
            </button>
          </>
        }
      >
        <StartedDetails idLabel="Job ID" id={started?.job_id} playbackUrl={started?.playback_url} />
        <p className="mt-4 text-small text-ink-muted">
          Transcoding runs in the background. Progress and logs are on the Jobs page.
        </p>
      </Modal>
    </>
  )
}

export function StartedDetails({
  idLabel,
  id,
  playbackUrl,
}: {
  idLabel: string
  id?: string
  playbackUrl?: string
}) {
  return (
    <div className="space-y-3">
      <div>
        <p className="label">{idLabel}</p>
        <div className="mt-1 flex items-center gap-2">
          <code className="evidence flex-1 py-2">{id}</code>
          {id && <CopyButton text={id} />}
        </div>
      </div>
      {playbackUrl && (
        <div>
          <p className="label">Playback URL</p>
          <div className="mt-1 flex items-center gap-2">
            <code className="evidence flex-1 break-all py-2">{playbackUrl}</code>
            <CopyButton text={playbackUrl} />
          </div>
        </div>
      )}
    </div>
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
        <p className="text-small text-ink-muted">No clips — the whole input is transcoded.</p>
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
      <p className="mt-2 text-micro text-ink-muted">
        Drop-frame timecodes may use “;” before the frames (e.g. 00:01:00;02).
      </p>
    </SubSection>
  )
}

