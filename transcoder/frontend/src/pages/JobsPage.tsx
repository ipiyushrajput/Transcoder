/**
 * Jobs: VOD jobs and live channels, each in its own tab, newest first.
 *
 * Loaded fresh on every visit (it is its own page), then refreshed hourly or with Refresh.
 * Logs of a running job refresh every 10 s while their dialog is open. Clone and Edit open
 * the VOD or Live page with the job id in the URL; a job just started arrives as
 * ?type=<vod|live>&new=<id>: its tab is open and its row is highlighted.
 */

import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { api } from '../api/client'
import type { Job, JobDetail, JobStatus, JobType } from '../api/types'
import { PageBody, PageHeader } from '../components/layout/PageHeader'
import { Modal } from '../components/Modal'
import { LivePreview } from '../components/LivePreview'
import { LiveAdControls } from '../components/LiveAdControls'
import { LiveInputs } from '../components/LiveInputs'
import { LiveOverlays } from '../components/LiveOverlays'
import { inputsFrom, type LiveInput } from '../lib/inputs'
import { describeWindow, overlayLabel, overlaysFrom } from '../lib/overlays'
import { smallestHeight } from '../lib/variant'
import { subtitlesFrom } from '../lib/subtitles'
import { describeAdMarkers } from '../lib/adMarkers'
import {
  Card,
  CopyButton,
  EmptyState,
  InlineAlert,
  LiveChip,
  MetricRow,
  MetricTile,
  Pagination,
  ProgressBar,
  SegmentedControl,
  Spinner,
  Tabs,
  cx,
} from '../components/ui'
import {
  IconClone,
  IconEdit,
  IconInfo,
  IconLogs,
  IconPlay,
  IconRefresh,
  IconStop,
  IconTrash,
  IconUpload,
} from '../components/ui/icons'
import { formatBitrate, formatDateTime, parseServerTime, secsToHMS, shortId } from '../lib/format'
import { goTo, jobTypeParam, pageUrl, readParam } from '../lib/nav'
import { buildCopyConfig } from '../lib/prefill'
import { STATUS_CHIP, STATUSES, stageLabel, statusLabel } from '../lib/status'
import { describeFps, describeGop, describeResolution } from '../lib/variant'

const PER_PAGE = 15
const HOUR = 3_600_000

const isStarting = (job: Job) => job.type === 'LIVE' && job.status === 'PENDING'
const canStart = (job: Job) => job.type === 'LIVE' && !['RUNNING', 'PENDING'].includes(job.status)

export function JobsPage() {
  const queryClient = useQueryClient()
  const [page, setPage] = useState(1)
  const [type, setType] = useState<JobType>(() => jobTypeParam(window.location.search))
  const [status, setStatus] = useState<'' | JobStatus>('')
  const [detailId, setDetailId] = useState<string | null>(null)
  const [logsJob, setLogsJob] = useState<Job | null>(null)
  const [actionError, setActionError] = useState('')
  const [busy, setBusy] = useState<string | null>(null)

  const jobs = useQuery({
    queryKey: ['jobs', { page, type, status }],
    queryFn: () => api.listJobs({ page, per_page: PER_PAGE, type, status }),
    // A channel that is starting is followed until it runs or fails.
    refetchInterval: (q) => (q.state.data?.jobs.some(isStarting) ? 3000 : HOUR),
    refetchOnWindowFocus: false,
  })
  const health = useQuery({ queryKey: ['health'], queryFn: api.health, refetchInterval: HOUR })
  // One small call for the tiles (counts by status, what is running now).
  const summary = useQuery({ queryKey: ['jobs', 'summary'], queryFn: api.jobsSummary, refetchInterval: HOUR })

  // A job just started from VOD or Live: highlight its row for a moment.
  const [fresh, setFresh] = useState<string | null>(() => readParam(window.location.search, 'new'))
  useEffect(() => {
    if (!fresh) return
    window.history.replaceState(null, '', pageUrl('jobs', { type: type.toLowerCase() }))
    const t = window.setTimeout(() => setFresh(null), 6000)
    return () => window.clearTimeout(t)
  }, [fresh]) // eslint-disable-line react-hooks/exhaustive-deps -- once, for the job that arrived

  // The tab is kept in the address, so a reload or a shared link opens the same one.
  const openTab = (t: JobType) => {
    setType(t)
    setStatus('')
    setPage(1)
    window.history.replaceState(null, '', pageUrl('jobs', { type: t.toLowerCase() }))
  }

  // The tiles and tab counts change when a channel has finished starting.
  const starting = jobs.data?.jobs.some(isStarting) ?? false
  useEffect(() => {
    if (!starting) void queryClient.invalidateQueries({ queryKey: ['jobs', 'summary'] })
  }, [starting, queryClient])

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['jobs'] })
    void queryClient.invalidateQueries({ queryKey: ['health'] })
  }

  const run = async (job: Job, label: string, action: () => Promise<unknown>) => {
    setActionError('')
    setBusy(job.job_id)
    try {
      await action()
      refresh()
    } catch (e) {
      setActionError(`${label} “${job.name}” failed: ${(e as Error).message}`)
    } finally {
      setBusy(null)
    }
  }

  const stop = (job: Job) => {
    const what = job.type === 'LIVE' ? 'Stop live channel' : job.status === 'PENDING' ? 'Remove queued VOD job' : 'Cancel VOD job'
    if (!window.confirm(`${what} “${job.name}”?`)) return
    void run(job, 'Stopping', () => (job.type === 'VOD' ? api.stopVod(job.job_id) : api.stopLive(job.job_id)))
  }
  // The request answers once the channel runs, fails, or has taken 20 s. The row shows
  // "Starting" meanwhile and can be stopped, so it is not held busy.
  const start = async (job: Job) => {
    setActionError('')
    setBusy(job.job_id)
    const shown = window.setTimeout(() => { setBusy(null); refresh() }, 700)
    try {
      await api.startChannel(job.job_id)
    } catch (e) {
      setActionError(`Starting “${job.name}” failed: ${(e as Error).message}`)
    }
    window.clearTimeout(shown)
    setBusy(null)
    refresh()
  }
  const retryUpload = (job: Job) =>
    void run(job, 'Retrying the upload of', () => api.retryUpload(job.job_id))
  const remove = (job: Job) => {
    if (!window.confirm(`Delete “${job.name}”? This cannot be undone.`)) return
    void run(job, 'Deleting', () => api.deleteJob(job.job_id))
  }
  const clone = (job: Job) => goTo(job.type === 'VOD' ? 'vod' : 'live', { clone: job.job_id })
  const edit = (job: Job) => goTo('live', { edit: job.job_id })

  const total = jobs.data?.total ?? 0
  const pages = Math.max(1, Math.ceil(total / PER_PAGE))
  const running = summary.data
  const counts = summary.data?.by_type
  const tabLabel = (t: JobType, text: string) => {
    const n = counts && Object.values(counts[t] ?? {}).reduce((a, b) => a + b, 0)
    return n === undefined ? text : `${text} (${n})`
  }

  const pagination = total > PER_PAGE && (
    <Pagination
      label={`${(page - 1) * PER_PAGE + 1} to ${Math.min(page * PER_PAGE, total)} of ${total}`}
      hasPrevious={page > 1}
      hasNext={page < pages}
      busy={jobs.isFetching}
      onPrevious={() => setPage(page - 1)}
      onNext={() => setPage(page + 1)}
    />
  )

  return (
    <>
      <PageHeader
        title="Jobs"
        actions={
          <button type="button" className="btn-ghost" onClick={refresh} disabled={jobs.isFetching}>
            {jobs.isFetching ? <Spinner size={14} label="Refreshing" /> : <IconRefresh size={15} />}
            Refresh
          </button>
        }
      />
      <PageBody>
        <MetricRow>
          <MetricTile label="VOD encoding" tone="blue" value={running?.vod_running ?? ''}
            note={health.data
              ? `of ${health.data.limits.max_vod_jobs} allowed${running?.vod_queued ? ` · ${running.vod_queued} queued` : ''}`
              : undefined} />
          <MetricTile label="Live on air" tone="clean" value={running?.live_running ?? ''}
            note={health.data ? `of ${health.data.limits.max_live_channels} allowed` : undefined} />
          <MetricTile label="Completed" note={type === 'LIVE' ? 'Live' : 'VOD'} value={counts ? counts[type].COMPLETED ?? 0 : ''} />
          <MetricTile label="Failed" note={type === 'LIVE' ? 'Live' : 'VOD'}
            tone={(counts?.[type].FAILED ?? 0) > 0 ? 'pink' : 'default'} value={counts ? counts[type].FAILED ?? 0 : ''} />
        </MetricRow>

        <Card>
          <div className="px-5 pt-2">
            <Tabs value={type} onChange={openTab}
              tabs={[{ id: 'VOD', label: tabLabel('VOD', 'VOD') }, { id: 'LIVE', label: tabLabel('LIVE', 'Live') }]} />
          </div>
          <div className="px-5 py-4">
            <div>
              <p className="field-label">Status</p>
              <SegmentedControl
                ariaLabel="Filter by status"
                value={status}
                options={[{ value: '', label: 'All' }, ...STATUSES[type].map((s) => ({ value: s, label: statusLabel(s, type) }))]}
                onChange={(v) => { setStatus(v as '' | JobStatus); setPage(1) }}
              />
            </div>
          </div>

          {actionError && <div className="px-5 pb-3"><InlineAlert tone="error">{actionError}</InlineAlert></div>}
          {jobs.isError && <div className="px-5 pb-3"><InlineAlert tone="error">{(jobs.error as Error).message}</InlineAlert></div>}
          {pagination && <div className="card-divider px-5 py-3">{pagination}</div>}

          <div className="card-divider overflow-x-auto">
            {jobs.isLoading ? (
              <div className="flex justify-center py-12"><Spinner label="Loading jobs" /></div>
            ) : (jobs.data?.jobs.length ?? 0) === 0 ? (
              <EmptyState
                title={type === 'LIVE' ? 'No live channels' : 'No VOD jobs'}
                detail={status ? 'Nothing matches this filter.' : undefined}
              />
            ) : (
              <table className="table table-hover table-compact">
                <thead>
                  <tr>
                    <th>Channel</th>
                    <th>Status</th>
                    <th>Output</th>
                    <th>Created</th>
                    <th>{type === 'LIVE' ? 'Uptime / ended' : 'Progress / finished'}</th>
                    <th className="text-right">Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {jobs.data!.jobs.map((job) => (
                    <tr key={job.job_id} className={cx(fresh === job.job_id && 'bg-brand-50')}>
                      <td className="max-w-[240px]">
                        <p className="truncate font-semibold text-ink" title={job.name}>{job.name}</p>
                        <p className="truncate font-mono text-micro text-ink-muted" title={job.input_url}>
                          {shortId(job.job_id)} · {job.input_url}
                        </p>
                      </td>
                      <td><span className={STATUS_CHIP[job.status]}>{statusLabel(job.status, job.type)}</span></td>
                      <td className="whitespace-nowrap text-small text-ink-soft">
                        {job.output_type} → {job.output_destination}
                        {job.playback_url && (
                          <div className="mt-1"><CopyButton text={job.playback_url} label="Copy URL" className="!px-2 !py-1" /></div>
                        )}
                      </td>
                      <td className="whitespace-nowrap font-mono text-micro text-ink-muted">
                        <DateTimeCell value={job.created_at} />
                      </td>
                      <td className="min-w-[140px]"><ProgressCell job={job} /></td>
                      <td>
                        <RowActions
                          job={job}
                          busy={busy === job.job_id}
                          onDetails={() => setDetailId(job.job_id)}
                          onLogs={() => setLogsJob(job)}
                          onClone={() => clone(job)}
                          onEdit={() => edit(job)}
                          onStart={() => void start(job)}
                          onStop={() => stop(job)}
                          onDelete={() => remove(job)}
                          onRetryUpload={() => retryUpload(job)}
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
          {pagination && <div className="card-divider px-5 py-3">{pagination}</div>}
        </Card>
      </PageBody>

      <JobDetailModal jobId={detailId} onStart={(job) => void start(job)} onClose={() => setDetailId(null)} />
      <LogsModal job={logsJob} jobs={jobs.data?.jobs ?? []} onClose={() => setLogsJob(null)} />
    </>
  )
}

// ----------------------------------------------------------------------------- cells ---

function DateTimeCell({ value }: { value: string | null }) {
  const d = parseServerTime(value)
  if (!d) return null
  return (
    <>
      <span className="block">{d.toLocaleDateString([], { year: 'numeric', month: 'short', day: '2-digit' })}</span>
      <span className="block">{d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</span>
    </>
  )
}

export function ProgressCell({ job, now = Date.now() }: { job: Job; now?: number }) {
  const started = parseServerTime(job.started_at)
  if (job.status === 'RUNNING') {
    if (job.type === 'LIVE') {
      // Live has no end, so no percentage: a running indicator and its uptime instead.
      return (
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <LiveChip label="Running" live />
            {job.loop_active && <span className="chip-violet">Loop</span>}
          </div>
          {job.input_name && <p className="max-w-[180px] truncate text-micro font-semibold text-ink-soft" title={job.input_name}>{job.input_name}</p>}
          {started && <p className="font-mono text-micro text-ink-muted">Uptime {secsToHMS((now - started.getTime()) / 1000)}</p>}
        </div>
      )
    }
    const pct = typeof job.progress_pct === 'number' ? job.progress_pct : 0
    return <ProgressBar value={pct / 100} label={`${pct}% · ${stageLabel(job.stage) || 'encoding'}`} />
  }
  if (job.status === 'PENDING') {
    return <span className="text-small text-ink-muted">{job.type === 'LIVE' ? 'Reading the input' : 'Queued'}</span>
  }
  const done = parseServerTime(job.completed_at)
  if (!done) return null
  return (
    <div>
      {job.status === 'FAILED' && job.error_stage && (
        <p className="text-micro text-pink-600">Failed while {stageLabel(job.error_stage)}</p>
      )}
      <p className="font-mono text-micro text-ink-soft"><DateTimeCell value={job.completed_at} /></p>
      {started && (
        <p className="text-micro text-ink-muted">
          {job.type === 'LIVE' ? 'On air for' : 'Transcode duration'}{' '}
          <span className="font-mono">{secsToHMS((done.getTime() - started.getTime()) / 1000)}</span>
        </p>
      )}
    </div>
  )
}

function IconAction({
  title,
  onClick,
  disabled,
  tone = 'brand',
  children,
}: {
  title: string
  onClick: () => void
  disabled?: boolean
  tone?: 'brand' | 'pink'
  children: ReactNode
}) {
  return (
    <button
      type="button"
      title={title}
      aria-label={title}
      disabled={disabled}
      onClick={onClick}
      className={cx(
        'btn-quiet px-1.5',
        tone === 'pink' && 'text-pink-600 hover:bg-pink-50',
      )}
    >
      {children}
    </button>
  )
}

function RowActions({
  job, busy, onDetails, onLogs, onClone, onEdit, onStart, onStop, onDelete, onRetryUpload,
}: {
  job: Job
  busy: boolean
  onDetails: () => void
  onLogs: () => void
  onClone: () => void
  onEdit: () => void
  onStart: () => void
  onStop: () => void
  onDelete: () => void
  onRetryUpload: () => void
}) {
  const running = job.status === 'RUNNING' || job.status === 'PENDING'
  return (
    <div className="flex justify-end gap-0.5">
      {canStart(job) && (
        <IconAction title="Start this channel" onClick={onStart} disabled={busy}><IconPlay size={16} /></IconAction>
      )}
      <IconAction title="Details" onClick={onDetails}><IconInfo size={16} /></IconAction>
      <IconAction title="Logs" onClick={onLogs}><IconLogs size={16} /></IconAction>
      <IconAction title="Clone into a new job" onClick={onClone} disabled={busy}><IconClone size={16} /></IconAction>
      {job.type === 'LIVE' && (
        <IconAction title="Edit this channel" onClick={onEdit} disabled={busy}><IconEdit size={16} /></IconAction>
      )}
      {job.upload_retryable && (
        <IconAction title="Retry the S3 upload (no re-encode)" onClick={onRetryUpload} disabled={busy}><IconUpload size={16} /></IconAction>
      )}
      {running ? (
        <IconAction title={job.type === 'VOD' ? 'Cancel' : 'Stop'} tone="pink" onClick={onStop} disabled={busy}><IconStop size={16} /></IconAction>
      ) : (
        <IconAction title="Delete" tone="pink" onClick={onDelete} disabled={busy}><IconTrash size={16} /></IconAction>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------- dialogs ---

function Row({ label, value, mono }: { label: string; value: ReactNode; mono?: boolean }) {
  if (value === null || value === undefined || value === '') return null
  return (
    <div className="grid grid-cols-[150px_1fr] gap-3 py-1">
      <dt className="label pt-0.5">{label}</dt>
      <dd className={cx('break-all text-small text-ink', mono && 'font-mono')}>{value}</dd>
    </div>
  )
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="border-t border-surface-line pt-3 first:border-t-0 first:pt-0">
      <h3 className="mb-1.5 text-card text-ink">{title}</h3>
      <dl>{children}</dl>
    </section>
  )
}

function JobDetailModal({ jobId, onStart, onClose }: { jobId: string | null; onStart: (job: Job) => void; onClose: () => void }) {
  const detail = useQuery({
    queryKey: ['job', jobId],
    queryFn: () => api.getJob(jobId!),
    enabled: !!jobId,
    refetchOnMount: 'always',
  })
  const job = detail.data
  return (
    <Modal
      open={!!jobId}
      size="xl"
      title={job?.name ?? 'Job details'}
      subtitle={jobId ? <span className="font-mono">{jobId}</span> : undefined}
      status={job ? <span className={STATUS_CHIP[job.status]}>{statusLabel(job.status, job.type)}</span> : undefined}
      actions={job ? (
        <>
          {canStart(job) && (
            <button type="button" className="btn-primary btn-sm" onClick={() => { onStart(job); onClose() }}>
              <IconPlay size={14} /> Start channel
            </button>
          )}
          <CopyButton text={() => JSON.stringify(buildCopyConfig(job), null, 2)} label="Copy config" />
        </>
      ) : undefined}
      onClose={onClose}
    >
      {detail.isLoading && <div className="flex justify-center py-10"><Spinner /></div>}
      {detail.isError && <InlineAlert tone="error">{(detail.error as Error).message}</InlineAlert>}
      {job && <JobDetailBody job={job} />}
    </Modal>
  )
}

const withOverlays = (job: JobDetail) => {
  const o = job.options as Record<string, unknown> | null | undefined
  return !!o?.overlays_on_air || overlaysFrom(o?.overlays).length > 0
}

/** The input thumbnail and, for a channel with overlays, what viewers get. */
function LivePictures({ job }: { job: JobDetail }) {
  const both = withOverlays(job)
  const [view, setView] = useState<'input' | 'output'>(both ? 'output' : 'input')
  return (
    <>
      <div className="mb-1.5 flex max-w-xl items-center justify-between gap-3">
        <h3 className="text-card text-ink">{both ? 'Preview' : 'Input preview'}</h3>
        {both && <SegmentedControl ariaLabel="Preview of" value={view} onChange={setView}
          options={[{ value: 'input', label: 'Input' }, { value: 'output', label: 'Output' }]} />}
      </div>
      <div className="max-w-xl"><LivePreview key={view} channelId={job.job_id} view={view} /></div>
    </>
  )
}

function JobDetailBody({ job }: { job: JobDetail }) {
  return (
    <div className="space-y-4">
      {job.error_message && (
        <div>
          <p className="label mb-1">Error</p>
          <pre className="evidence max-h-48 overflow-auto whitespace-pre-wrap text-pink-600">{job.error_message.slice(-2000)}</pre>
        </div>
      )}
      {job.type === 'LIVE' && job.status === 'RUNNING' && (
        <section>
          <LivePictures job={job} />
        </section>
      )}
      {job.type === 'LIVE' && job.status === 'RUNNING' && job.output_type === 'HLS' && (
        <section className="border-t border-surface-line pt-3">
          <h3 className="mb-1.5 text-card text-ink">Inputs</h3>
          <LiveInputs channelId={job.job_id} />
        </section>
      )}
      {job.type === 'LIVE' && job.status === 'RUNNING' && withOverlays(job) && (
        <section className="border-t border-surface-line pt-3">
          <h3 className="mb-1.5 text-card text-ink">Overlays</h3>
          <LiveOverlays channelId={job.job_id} smallest={smallestHeight(job.variants ?? [])} />
        </section>
      )}
      {job.type === 'LIVE' && job.status === 'RUNNING' && job.output_type === 'HLS' && (
        <section className="border-t border-surface-line pt-3">
          <h3 className="mb-1.5 text-card text-ink">Ad breaks</h3>
          <LiveAdControls channelId={job.job_id} />
        </section>
      )}
      <Section title="Job">
        <Row label="Type" value={job.type} />
        {job.type === 'VOD' && <Row label="Stage" value={job.stage ? stageLabel(job.stage) : null} />}
        {job.error_stage && <Row label="Failed while" value={stageLabel(job.error_stage)} />}
        {job.upload_retryable && <Row label="Upload" value="Kept on the server. Use Retry upload." />}
        <Row label="Created" value={formatDateTime(job.created_at)} mono />
        <Row label="Started" value={formatDateTime(job.started_at)} mono />
        <Row label="Finished" value={job.completed_at ? formatDateTime(job.completed_at) : null} mono />
        <Row label="Playback URL" value={job.playback_url} mono />
      </Section>
      <Section title="Input">
        <Row label="Input type" value={job.input_type} />
        <Row label="Input URL" value={job.input_url} mono />
        {inputsFrom(job.options) && (
          <Row label="Inputs" value={
            <ul>{((job.options as Record<string, unknown>).inputs as LiveInput[]).map((i) => (
              <li key={i.id}>{i.name} ({i.type}){i.id === (job.options as Record<string, unknown>).default_input ? ', default' : ''}</li>
            ))}</ul>
          } />
        )}
        {job.type === 'LIVE' && <Row label="Loop input" value={job.loop_input ? 'Enabled' : 'Disabled'} />}
        <Row label="Subtitle URL" value={job.subtitle_url} mono />
        <Row label="Subtitle language" value={job.subtitle_url ? job.subtitle_language : null} />
        {job.clips?.length > 0 && (
          <Row label={`Clips (${job.clips.length})`} mono value={
            <ol>{job.clips.map((c, i) => <li key={i}>{i + 1}. {c.start_timecode} → {c.end_timecode}</li>)}</ol>
          } />
        )}
      </Section>
      <Section title="Output">
        <Row label="Format" value={job.output_type} />
        <Row label="Destination" value={job.output_destination} />
        <Row label="Local path" value={job.output_destination === 'LOCAL' ? job.local_path : null} mono />
        <Row label="S3 bucket" value={job.output_destination === 'S3' ? job.s3_bucket : null} mono />
        <Row label="S3 path" value={job.output_destination === 'S3' ? job.s3_path : null} mono />
        <Row label="CloudFront" value={job.output_destination === 'S3' ? job.s3_cloudfront_domain : null} mono />
        <Row label="MediaPackage URL" value={job.output_destination === 'MEDIAPACKAGE' ? job.mediapackage_url : null} mono />
        <Row label="MediaPackage user" value={job.output_destination === 'MEDIAPACKAGE' ? job.mediapackage_user : null} />
        <Row label="MediaPackage password" value={job.output_destination === 'MEDIAPACKAGE' ? (job.mediapackage_password_set ? 'Set (hidden)' : 'Not set') : null} />
        <Row label="RTMP output" value={job.output_type === 'RTMP' ? job.rtmp_output_url : null} mono />
        <Row label="Master playlist" value={job.master_filename} mono />
        <Row label="Segment length" value={job.segment_length ? `${job.segment_length} s` : null} />
        <Row label="Playlist type" value={job.hls_playlist_type} />
        <Row label="Playlist window" value={job.hls_list_size} />
        <Row label="HLS flags" value={job.hls_flags} mono />
        <Row label="Encoder preset" value={job.preset} />
      </Section>
      {job.options && Object.keys(job.options).length > 0 && (
        <Section title="Picture & sound">
          <Row label="Deinterlace" value={job.options.deinterlace} />
          <Row label="Aspect handling" value={job.options.aspect_mode} />
          <Row label="Output aspect" value={job.options.output_aspect} />
          <Row label="Colour tags" value={job.options.color} />
          <Row label="Audio sample rate" value={job.options.audio_sample_rate} />
          <Row label="Audio channels" value={job.options.audio_channels} />
          {!(job.type === 'LIVE' && job.status === 'RUNNING') && overlaysFrom((job.options as Record<string, unknown>).overlays).length > 0 && (
            <Row label="Overlays" value={
              <ul>{overlaysFrom((job.options as Record<string, unknown>).overlays).map((o) => (
                <li key={o.id}>{overlayLabel(o.type)}: {describeWindow(o, job.type === 'LIVE' ? 'live' : 'vod')}</li>
              ))}</ul>
            } />
          )}
          {job.type === 'LIVE' && (job.options as Record<string, unknown>).ad_markers != null && (
            <Row label="Ad markers" value={describeAdMarkers((job.options as Record<string, unknown>).ad_markers)} />
          )}
          {job.type === 'LIVE' && subtitlesFrom((job.options as Record<string, unknown>).subtitles).mode !== 'off' && (
            <Row label="Subtitle track" value={(() => {
              const s = subtitlesFrom((job.options as Record<string, unknown>).subtitles)
              return `${s.name ? `${s.name} (${s.language})` : s.language}, ${s.mode === 'input' ? 'from the input' : 'converted from captions'}`
            })()} />
          )}
          {job.type === 'LIVE' && (job.options as Record<string, unknown>).captions != null && (
            <Row label="Captions" value={(() => {
              const c = (job.options as Record<string, { mode?: string; channel?: string; language?: string }>).captions
              return c.mode === 'off' ? 'Removed' : `${c.mode === 'passthrough' ? 'Pass through' : 'Auto'} · ${c.channel ?? 'CC1'} · ${c.language ?? 'en'}`
            })()} />
          )}
          {job.type === 'VOD' && (
            <>
              <Row label="Loudness" value={job.options.loudnorm_enabled
                ? `EBU R128 · I ${job.options.loudnorm_i ?? -23} · LRA ${job.options.loudnorm_lra ?? 7} · TP ${job.options.loudnorm_tp ?? -2}`
                : 'Not normalised'} />
              <Row label="Thumbnails" value={job.options.thumbnails_enabled ? 'Every 10 s' : null} />
              <Row label="SCTE-35 PID" value={job.options.scte35_pid_in_pmt === false ? 'Not declared' : (job.options.scte35_pid || '0x1F4')} mono />
            </>
          )}
        </Section>
      )}
      {job.variants?.length > 0 && (
        <section className="border-t border-surface-line pt-3">
          <h3 className="mb-2 text-card text-ink">Renditions ({job.variants.length})</h3>
          <div className="overflow-x-auto rounded-tile border border-surface-line">
            <table className="table">
              <thead>
                <tr><th>Resolution</th><th>Codec</th><th className="text-right">Rate</th><th>FPS</th><th>GOP</th><th>Profile</th><th>Audio</th></tr>
              </thead>
              <tbody>
                {job.variants.map((v, i) => (
                  <tr key={i}>
                    <td className="font-mono text-small">{describeResolution(v)}</td>
                    <td className="text-small">
                      {v.video_codec}
                      {v.av1_preset != null && <span className="ml-1 font-mono text-micro text-ink-muted">p{v.av1_preset} · .{v.av1_segment_ext ?? 'm4s'}</span>}
                    </td>
                    <td className="text-right font-mono text-small">
                      {v.rate_control === 'crf' ? `CRF ${v.crf} ≤ ${formatBitrate(v.maxrate || v.video_bitrate || 0)}` : formatBitrate(v.video_bitrate ?? 0)}
                    </td>
                    <td className="font-mono text-small">{describeFps(v.framerate)}</td>
                    <td className="font-mono text-small">{describeGop(v.gop_seconds, job.segment_length ?? 6)}</td>
                    <td className="text-small">{v.profile ? `${v.profile} ${v.level ?? ''}` : 'Auto'}</td>
                    <td className="text-small">{v.audio_codec} · <span className="font-mono">{Math.round(v.audio_bitrate / 1000)}k</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
      {job.resolved?.rungs && job.resolved.rungs.length > 0 && (
        <section className="border-t border-surface-line pt-3">
          <h3 className="mb-2 text-card text-ink">As encoded (follow-source values resolved)</h3>
          <div className="overflow-x-auto rounded-tile border border-surface-line">
            <table className="table">
              <thead><tr><th>Rendition</th><th>Size</th><th>FPS</th><th>GOP</th><th>Pixel format</th></tr></thead>
              <tbody>
                {job.resolved.rungs.map((r) => (
                  <tr key={r.name}>
                    <td className="font-mono text-small">{r.name}</td>
                    <td className="font-mono text-small">{r.width}×{r.height}</td>
                    <td className="font-mono text-small">{r.fps}</td>
                    <td className="font-mono text-small">{r.gop_frames} frames</td>
                    <td className="font-mono text-small">{r.pix_fmt}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
      {job.esam_enabled && (
        <Section title="Ad signaling (ESAM)">
          <Row label="SCC XML" value={job.esam_scc_xml ? <pre className="evidence manifest-pane max-h-60 whitespace-pre-wrap">{job.esam_scc_xml}</pre> : null} />
          <Row label="MCC XML" value={job.esam_mcc_xml ? <pre className="evidence manifest-pane max-h-60 whitespace-pre-wrap">{job.esam_mcc_xml}</pre> : null} />
        </Section>
      )}
    </div>
  )
}

function LogsModal({ job, jobs, onClose }: { job: Job | null; jobs: Job[]; onClose: () => void }) {
  // Follow the job's live status from the list, so polling stops when it finishes.
  const current = job ? jobs.find((j) => j.job_id === job.job_id) ?? job : null
  const running = current?.status === 'RUNNING'
  const [kind, setKind] = useState<'job' | 'ffmpeg' | 'error'>('job')
  // Polling stops after 15 minutes: the job list (and so `running`) refreshes only hourly.
  const [openedAt, setOpenedAt] = useState(() => Date.now())
  useEffect(() => {
    setKind('job')
    setOpenedAt(Date.now())
  }, [job?.job_id])
  const lines = kind === 'ffmpeg' ? 1000 : 300
  const logs = useQuery({
    queryKey: ['logs', job?.job_id, kind],
    queryFn: () => api.getJobLogs(job!.job_id, lines, kind),
    enabled: !!job,
    // Every 30 s while the job runs (paused in a hidden tab), for at most 15 minutes.
    refetchInterval: () => (running && Date.now() - openedAt < 15 * 60_000 ? 30_000 : false),
    refetchOnMount: 'always',
  })
  const bottom = useRef<HTMLSpanElement>(null)
  useEffect(() => {
    bottom.current?.scrollIntoView({ block: 'end' })
  }, [logs.data])

  return (
    <Modal
      open={!!job}
      size="xl"
      title={current?.name ?? 'Logs'}
      subtitle={job ? <span className="font-mono">{job.job_id}</span> : undefined}
      status={current ? <span className={STATUS_CHIP[current.status]}>{statusLabel(current.status, current.type)}</span> : undefined}
      actions={
        <div className="flex items-center gap-2">
          {current?.type === 'VOD' && (
            <SegmentedControl
              ariaLabel="Log"
              value={kind}
              options={[{ value: 'job', label: 'Job' }, { value: 'ffmpeg', label: 'FFmpeg' }, { value: 'error', label: 'Errors' }]}
              onChange={(v) => setKind(v as 'job' | 'ffmpeg' | 'error')}
            />
          )}
          <button type="button" className="btn-ghost btn-sm" onClick={() => void logs.refetch()} disabled={logs.isFetching}>
            <IconRefresh size={14} />
            Refresh
          </button>
        </div>
      }
      footer={<p className="mr-auto text-micro text-ink-muted">{running ? 'Refreshing every 30 s' : `Last ${lines} lines`}</p>}
      onClose={onClose}
    >
      {logs.isLoading ? (
        <div className="flex justify-center py-10"><Spinner label="Loading logs" /></div>
      ) : logs.isError ? (
        <InlineAlert tone="error">{(logs.error as Error).message}</InlineAlert>
      ) : (
        <pre className="evidence manifest-pane max-h-[55vh] overflow-auto whitespace-pre-wrap break-all">
          {logs.data?.logs || 'No logs for this job yet.'}
          <span ref={bottom} />
        </pre>
      )}
    </Modal>
  )
}
