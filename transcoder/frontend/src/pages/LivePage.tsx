/**
 * Live transcoding channel. Opened as /transcoder/live?edit=<job_id>, the form is bound to
 * that channel: saving updates the same job in place and restarts it, never creating a second
 * job. ?clone=<job_id> seeds a new channel instead. Saving goes straight to the live channels.
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../api/client'
import type { EncodeOptions, LiveInputForm, LiveOutputForm, SourceInfo, Variant } from '../api/types'
import { EncodingOptions } from '../components/EncodingOptions'
import { AdMarkersCard } from '../components/AdMarkersCard'
import { AD_DEFAULTS, adMarkersProblems, type AdMarkers } from '../lib/adMarkers'
import { AdvancedSettings } from '../components/AdvancedSettings'
import { OverlaysCard } from '../components/OverlaysCard'
import { overlayProblem, overlaysFrom, type Overlay } from '../lib/overlays'
import { advancedFrom, type AdvancedValues } from '../lib/advanced'
import {
  chooseViewersGet, SUBTITLE_DEFAULTS, SUBTITLE_SOURCES, subtitlesProblem, VIEWERS_GET, viewersGet,
  type InputTracks, type SubtitlesForm, type ViewersGet,
} from '../lib/subtitles'
import { CAPTION_CHANNELS, CAPTION_DEFAULTS, CAPTION_MODES, captionsProblem, type CaptionsForm } from '../lib/captions'
import { CollapsibleCard } from '../components/CollapsibleCard'
import { InputUrlField } from '../components/InputUrlField'
import { PageBody, PageHeader } from '../components/layout/PageHeader'
import { VariantLadder } from '../components/VariantLadder'
import { InlineAlert, SegmentedControl, Spinner } from '../components/ui'
import { CheckboxField, FieldGrid, NumberInput, SelectInput, SubSection, TextInput } from '../components/ui/forms'
import { IconLive, IconRefresh } from '../components/ui/icons'
import { shortId } from '../lib/format'
import { useAllowedDestinations, useKeepDestinationAllowed } from '../lib/destinations'
import { DefaultChoice, InputList } from '../components/InputList'
import { allInputs, defaultInput, inputProblem, inputsPayload, NO_MORE_INPUTS, type MoreInputs } from '../lib/inputs'
import { guardUnsaved, leaveForJobs, pageUrl, readParam } from '../lib/nav'
import { smallestHeight, sourceInfoFromProbe } from '../lib/variant'
import {
  buildLivePrefill,
  DEFAULT_ENCODE_OPTIONS,
  INPUT_PLACEHOLDERS,
  LIVE_DEFAULT_INPUT,
  LIVE_DEFAULT_OUTPUT,
  LIVE_HLS_FLAGS,
  LIVE_INPUT_TYPES,
  LIVE_PRESETS,
} from '../lib/prefill'

const DEST_LABEL: Record<string, string> = { LOCAL: 'Server directory', S3: 'Amazon S3', MEDIAPACKAGE: 'MediaPackage' }

type Errors = Partial<Record<'channel_name' | 'input_url' | 'inputs' | 'variants' | 'rtmp' | 'mediapackage_url' | 'segment_length' | 'ad_markers' | 'captions' | 'subtitles' | 'overlays', string>>

export function LivePage() {
  const [input, setInput] = useState<LiveInputForm>(LIVE_DEFAULT_INPUT)
  const [moreInputs, setMoreInputs] = useState<MoreInputs>(NO_MORE_INPUTS)
  const [output, setOutput] = useState<LiveOutputForm>(LIVE_DEFAULT_OUTPUT)
  const [variants, setVariants] = useState<Variant[]>([])
  const [options, setOptions] = useState<EncodeOptions>(DEFAULT_ENCODE_OPTIONS)
  const [adMarkers, setAdMarkers] = useState<AdMarkers>(AD_DEFAULTS)
  const [captions, setCaptions] = useState<CaptionsForm>(CAPTION_DEFAULTS)
  const [subtitles, setSubtitles] = useState<SubtitlesForm>(SUBTITLE_DEFAULTS)
  const [tracks, setTracks] = useState<InputTracks | null>(null)
  const [advanced, setAdvanced] = useState<AdvancedValues>({})
  const [overlays, setOverlays] = useState<Overlay[]>([])
  const [overlaysOnAir, setOverlaysOnAir] = useState(false)
  const [overlayDraft, setOverlayDraft] = useState(false)
  const [source, setSource] = useState<SourceInfo | null>(null)
  const [errors, setErrors] = useState<Errors>({})
  const [submitError, setSubmitError] = useState('')
  const [submitting, setSubmitting] = useState(false)
  // Edit binds the form to an existing job; null = a new channel.
  const [edit, setEdit] = useState<{ jobId: string; wasRunning: boolean; passwordSet: boolean } | null>(null)
  const [cloneNote, setCloneNote] = useState('')
  const [loading, setLoading] = useState(false)
  const [saved, setSaved] = useState(false)

  const current = JSON.stringify([input, moreInputs, output, variants, options, adMarkers, captions, subtitles, advanced, overlays, overlaysOnAir])
  const baseline = useRef(current)
  const dirty = !saved && current !== baseline.current
  useEffect(() => guardUnsaved(dirty), [dirty])

  // ?edit=<id> or ?clone=<id>: load that channel into the form.
  useEffect(() => {
    const search = window.location.search
    const editId = readParam(search, 'edit')
    const id = editId ?? readParam(search, 'clone')
    if (!id) return
    setLoading(true)
    api.getJob(id)
      .then((job) => {
        const p = buildLivePrefill(job, editId ? 'edit' : 'clone')
        setInput(p.input)
        setMoreInputs(p.moreInputs)
        setOutput(p.output)
        setVariants(p.variants)
        setOptions(p.options)
        setAdMarkers(p.adMarkers)
        setCaptions(p.captions)
        setSubtitles(p.subtitles)
        const adv = advancedFrom((job.options as Record<string, unknown> | null)?.advanced)
        setAdvanced(adv)
        // What has already aired is not offered again.
        const ovs = overlaysFrom((job.options as Record<string, unknown> | null)?.overlays)
          .filter((o) => o.all_time || Date.parse(String(o.end)) > Date.now())
        const onAir = !!(job.options as Record<string, unknown> | null)?.overlays_on_air
        setOverlays(ovs)
        setOverlaysOnAir(onAir)
        baseline.current = JSON.stringify([p.input, p.moreInputs, p.output, p.variants, p.options, p.adMarkers, p.captions, p.subtitles, adv, ovs, onAir])
        if (p.mode === 'edit' && p.jobId) {
          setEdit({ jobId: p.jobId, wasRunning: p.wasRunning, passwordSet: p.passwordSet })
        } else {
          setCloneNote(`Copy of ${p.input.channel_name}` +
            (p.passwordSet ? '. Enter the MediaPackage password again.' : ''))
        }
      })
      .catch((e) => setSubmitError((e as Error).message))
      .finally(() => setLoading(false))
  }, [])

  const reset = () => {
    setInput(LIVE_DEFAULT_INPUT)
    setMoreInputs(NO_MORE_INPUTS)
    setOutput(LIVE_DEFAULT_OUTPUT)
    setVariants([])
    setOptions(DEFAULT_ENCODE_OPTIONS)
    setAdMarkers(AD_DEFAULTS)
    setCaptions(CAPTION_DEFAULTS)
    setSubtitles(SUBTITLE_DEFAULTS)
    setAdvanced({})
    setOverlays([])
    setOverlaysOnAir(false)
    setSource(null)
    setTracks(null)
    setErrors({})
    setSubmitError('')
    setEdit(null)
    setCloneNote('')
    baseline.current = JSON.stringify([LIVE_DEFAULT_INPUT, NO_MORE_INPUTS, LIVE_DEFAULT_OUTPUT, [], DEFAULT_ENCODE_OPTIONS, AD_DEFAULTS, CAPTION_DEFAULTS, SUBTITLE_DEFAULTS, {}, [], false])
    window.history.replaceState(null, '', window.location.pathname)
  }

  const adProblems = adMarkersProblems(adMarkers)
  const validate = (): boolean => {
    const e: Errors = {}
    const main = defaultInput(input, moreInputs)
    if (!input.channel_name.trim()) e.channel_name = 'Channel name is required'
    if (!input.input_url.trim()) e.input_url = 'Input URL is required'
    if (variants.length === 0) e.variants = 'Add at least one rendition'
    if (output.output_type === 'RTMP' && !output.rtmp_output_url.trim()) e.rtmp = 'RTMP output URL is required'
    if (output.output_type === 'HLS' && output.output_destination === 'MEDIAPACKAGE' && !output.mediapackage_url.trim())
      e.mediapackage_url = 'MediaPackage ingest URL is required'
    if (!(output.segment_length >= 1)) e.segment_length = 'At least 1 second'
    if (output.output_type === 'HLS' && adProblems.length) e.ad_markers = adProblems[0]
    const cc = captionsProblem(captions)
    if (cc) e.captions = cc
    const st = output.output_type === 'HLS' ? subtitlesProblem(subtitles, main.url, main.type, moreInputs.items.length ? null : tracks) : ''
    if (st) e.subtitles = st
    if (output.output_type === 'HLS') {
      const late = overlays.map((o) => overlayProblem(o, overlays, 'live', null)).find(Boolean)
      if (overlayDraft) e.overlays = 'Apply or cancel the overlay you are editing'
      else if (late) e.overlays = `Overlays: ${late}`
    }
    if (moreInputs.items.length) {
      const all = allInputs(input, moreInputs)
      const wrong = all.map((i) => (i.url.trim() || i.id !== moreInputs.firstId ? inputProblem(i, all) : '')).find(Boolean)
      if (wrong) e.inputs = wrong
      else if (output.output_type !== 'HLS') e.inputs = 'Several inputs need an HLS output. Remove the others, or choose HLS'
    }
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
      ...inputsPayload(input, moreInputs),
      ...output,
      ...options,
      ...(output.output_type === 'HLS' ? { ad_markers: adMarkers, captions, subtitles, overlays, overlays_on_air: overlaysOnAir || overlays.length > 0 } : {}),
      ...(Object.keys(advanced).length ? { advanced } : {}),
      variants,
    }
    try {
      let id: string
      if (edit) {
        await api.updateLive({ ...payload, channel_id: edit.jobId })
        id = edit.jobId
      } else {
        const r = await api.startLive(payload)
        id = r.channel_id ?? ''
      }
      setSaved(true)
      leaveForJobs('live', id)
    } catch (e) {
      setSubmitError((e as Error).message)
    } finally {
      setSubmitting(false)
    }
  }

  const allowedDest = useAllowedDestinations('live')
  const setDest = useCallback((d: string) => setOutput((o) => ({ ...o, output_destination: d })), [])
  useKeepDestinationAllowed(allowedDest, output.output_destination, setDest)
  const destOptions = allowedDest.map((d) => ({ value: d, label: DEST_LABEL[d] ?? d }))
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
        title={edit ? 'Edit live channel' : 'Create live channel'}
        back={{ href: pageUrl('live'), label: 'Live channels' }}
        subtitle={edit ? <span className="font-mono">{shortId(edit.jobId)}</span> : undefined}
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
        {loading && <div className="flex justify-center py-6"><Spinner label="Loading channel" /></div>}
        {edit?.wasRunning && (
          <InlineAlert tone="info">Saving restarts the running channel.</InlineAlert>
        )}
        {cloneNote && <InlineAlert tone="info">{cloneNote}</InlineAlert>}
        {errorCount > 0 && (
          <InlineAlert tone="error">
            Fix {errorCount === 1 ? 'one field' : `${errorCount} fields`} before saving: {Object.values(errors).join(' · ')}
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
              placeholder="e.g. Live-News-Channel"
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
          {moreInputs.items.length > 0 && (
            <div className="flex flex-wrap items-end gap-4">
              <TextInput className="w-full sm:w-72" label="Input name" value={moreInputs.firstName}
                onChange={(v) => setMoreInputs({ ...moreInputs, firstName: v })} />
              <div className="pb-2.5"><DefaultChoice name={moreInputs.firstName} checked={moreInputs.defaultId === moreInputs.firstId}
                onChange={() => setMoreInputs({ ...moreInputs, defaultId: moreInputs.firstId })} /></div>
            </div>
          )}
          <InputUrlField
            value={input.input_url}
            placeholder={INPUT_PLACEHOLDERS[input.input_type]}
            error={errors.input_url}
            validate={api.validateLiveInput}
            onProbe={(p) => setSource(sourceInfoFromProbe(p))}
            onTracks={(t) => setTracks(t ?? null)}
            onChange={(v) => setInput({ ...input, input_url: v })}
          />
          <div className="space-y-2 border-t border-surface-line pt-4">
            <CheckboxField
              checked={input.loop_input}
              onChange={(v) => setInput({ ...input, loop_input: v })}
              label="Loop input"
              description="Restart a file or VOD playlist when it ends"
            />
            {input.loop_input && continuous && (
              <InlineAlert tone="info">
                {input.input_type} never ends, so looping does not apply.
              </InlineAlert>
            )}
          </div>
          <InputList first={input} value={moreInputs} onChange={setMoreInputs} error={errors.inputs}
            disabled={isHls ? undefined : 'An RTMP re-stream has one input. Choose HLS output to add more and switch on air.'} />
        </CollapsibleCard>

        <OverlaysCard step={2} kind="live" value={overlays} onChange={setOverlays} smallest={smallestHeight(variants)}
          onAir={overlaysOnAir} onOnAir={setOverlaysOnAir} onDraft={setOverlayDraft}
          disabled={isHls ? undefined : 'An RTMP re-stream copies the video as it is, so nothing can be drawn on it. Choose HLS to use overlays.'} />

        <CollapsibleCard step={3} title="Output">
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
                  options={destOptions}
                  onChange={(v) => setOutput({ ...output, output_destination: v })}
                />
              </div>
              {dest === 'S3' && (
                <FieldGrid cols={3}>
                  <TextInput label="S3 bucket" mono value={output.s3_bucket} placeholder="Environment default"
                    onChange={(v) => setOutput({ ...output, s3_bucket: v })} />
                  <TextInput label="S3 path" mono value={output.s3_path} placeholder="live/channel-name"
                    onChange={(v) => setOutput({ ...output, s3_path: v })} />
                  <TextInput label="CloudFront domain" mono value={output.s3_cloudfront_domain} placeholder="Environment default"
                    onChange={(v) => setOutput({ ...output, s3_cloudfront_domain: v })} />
                </FieldGrid>
              )}
              {dest === 'LOCAL' && (
                <TextInput label="Output directory" mono value={output.local_path} placeholder="live/channel-name"
                  hint="Defaults to the channel name"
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
                    hint={edit?.passwordSet ? 'Blank keeps the stored one' : undefined}
                    onChange={(v) => setOutput({ ...output, mediapackage_password: v })} />
                </FieldGrid>
              )}
              <SubSection title="HLS packaging">
                <FieldGrid cols={4}>
                  <TextInput label="Master playlist name" mono value={output.master_filename}
                    onChange={(v) => setOutput({ ...output, master_filename: v })} />
                  <NumberInput label="Segment length (s)" value={output.segment_length} min={1} max={30}
                    error={errors.segment_length}
                    onChange={(n) => setOutput({ ...output, segment_length: n })} />
                  <NumberInput label="Playlist window" value={output.hls_list_size} min={1}
                    onChange={(n) => setOutput({ ...output, hls_list_size: Number.isNaN(n) ? 6 : n })} />
                  <SelectInput label="HLS flags" value={output.hls_flags} options={LIVE_HLS_FLAGS}
                    onChange={(v) => setOutput({ ...output, hls_flags: v })} />
                </FieldGrid>
              </SubSection>
            </>
          )}

          <SubSection title="Encoder">
            <FieldGrid cols={3}>
              <SelectInput label="Encoder preset" value={output.preset} options={LIVE_PRESETS}
                onChange={(v) => setOutput({ ...output, preset: v })} />
            </FieldGrid>
          </SubSection>
        </CollapsibleCard>

        <CollapsibleCard
          step={4}
          title="Video & audio"
          status={<span className={variants.length ? 'chip-blue' : 'chip-neutral'}>{variants.length} rendition{variants.length === 1 ? '' : 's'}</span>}
        >
          <VariantLadder mode="live" value={variants} onChange={setVariants} error={errors.variants}
            source={source} segmentLength={output.segment_length} />
          <EncodingOptions value={options} onChange={setOptions} source={source} />
          {isHls && (
            <SubSection title="Captions & subtitles">
              <div className="space-y-4">
              <FieldGrid cols={4}>
                <SelectInput label="Viewers get" value={viewersGet(captions, subtitles)} options={VIEWERS_GET}
                  onChange={(v) => {
                    const [cc, sub] = chooseViewersGet(v as ViewersGet, captions, subtitles, tracks)
                    setCaptions(cc)
                    setSubtitles(sub)
                  }} />
              </FieldGrid>
              {captions.mode !== 'off' && (
                <FieldGrid cols={4}>
                  <SelectInput label="Closed captions" value={captions.mode} options={CAPTION_MODES.filter((m) => m.value !== 'off')}
                    onChange={(v) => setCaptions({ ...captions, mode: v as CaptionsForm['mode'] })} />
                  <SelectInput label="Channel" value={captions.channel} options={CAPTION_CHANNELS}
                    onChange={(v) => setCaptions({ ...captions, channel: v })} />
                  <TextInput label="Language" mono value={captions.language} error={errors.captions}
                    onChange={(v) => setCaptions({ ...captions, language: v.trim() })} />
                  <TextInput label="Name in players" value={captions.name} placeholder="e.g. English CC"
                    onChange={(v) => setCaptions({ ...captions, name: v })} />
                </FieldGrid>
              )}
              {subtitles.mode !== 'off' && (
                <FieldGrid cols={4}>
                  <SelectInput label="Subtitle text from" value={subtitles.mode} options={SUBTITLE_SOURCES} error={errors.subtitles}
                    hint={subtitles.mode === 'input' && tracks?.subtitles.length
                      ? `Found: ${tracks.subtitles.map((t) => `${t.name ?? 'Track'} (${t.language ?? '?'})`).join(', ')}` : undefined}
                    onChange={(v) => setSubtitles({ ...subtitles, mode: v as SubtitlesForm['mode'] })} />
                  {subtitles.mode === 'captions' && (
                    <SelectInput label="Caption channel" value={subtitles.channel} options={CAPTION_CHANNELS.slice(0, 4)}
                      onChange={(v) => setSubtitles({ ...subtitles, channel: v })} />
                  )}
                  <TextInput label="Subtitle language" mono value={subtitles.language}
                    onChange={(v) => setSubtitles({ ...subtitles, language: v.trim() })} />
                  <TextInput label="Subtitle name" value={subtitles.name} placeholder="e.g. English"
                    onChange={(v) => setSubtitles({ ...subtitles, name: v })} />
                </FieldGrid>
              )}
              </div>
            </SubSection>
          )}
        </CollapsibleCard>

        <AdMarkersCard step={5} value={adMarkers} onChange={setAdMarkers} disabled={!isHls} problems={adProblems} />

        <AdvancedSettings kind="live" step={6} value={advanced} onChange={setAdvanced} />
      </PageBody>

    </>
  )
}
