/** Shapes the backend returns and accepts. Field names match the API exactly. */

export type JobType = 'VOD' | 'LIVE'
export type JobStatus = 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED' | 'STOPPED' | 'CANCELLED'

/** "source" = follow the input, resolved from a probe when the job starts. */
export const SOURCE = 'source'

export interface Variant {
  /** 'source' = the input's own size (width/height are then ignored). */
  resolution?: string
  width: number | null
  height: number | null
  video_codec: string
  /** cbr = constant bitrate (default); crf = quality-based, capped by maxrate. */
  rate_control?: 'cbr' | 'crf'
  video_bitrate: number | null
  crf?: number | null
  /** bits/s; empty = the video bitrate. */
  maxrate?: number | null
  /** bits/s; empty = 2 × maxrate. */
  bufsize?: number | null
  /** 'source', 'half' or a rate such as '25', '29.97', '30000/1001'. */
  framerate: string
  /** Legacy GOP in frames (ignored); use gop_seconds. */
  gop?: number | null
  /** 'source' = the segment length, or seconds. */
  gop_seconds?: string | number | null
  reference_frames?: number
  /** 'auto' lets the encoder choose. */
  profile?: string
  level?: string
  /** Empty = the job's preset. */
  preset?: string
  /** 0 = automatic. */
  threads?: number
  /** 'source' or a pixel format: yuv420p, yuvj420p, yuv420p10le, yuvj420p10le. */
  video_format?: string
  /** Appended to -x264-params / -x265-params. */
  extra_params?: string
  audio_codec: string
  audio_bitrate: number
  /** Legacy per-rung sample rate; the job-level audio_sample_rate wins. */
  sample_rate?: number | null
  av1_preset?: number | null
  av1_segment_ext?: 'm4s' | 'mp4' | null
}

/** Job-level picture and sound options (VOD and Live). */
export interface EncodeOptions {
  deinterlace: 'auto' | 'always' | 'never'
  aspect_mode: 'pad' | 'stretch' | 'crop'
  /** 'rung' = as set per rendition; 'source', '16:9', '4:3', '21:9' or 'W:H'. */
  output_aspect: string
  /** 'source', 'bt709', 'bt601', 'bt2020' or 'none'. */
  color: string
  /** 'source' or 32000 / 44100 / 48000. */
  audio_sample_rate: string
  /** 'source' or 1 / 2 / 6. */
  audio_channels: string
}

/** VOD-only options. */
export interface VodExtras {
  loudnorm_enabled: boolean
  loudnorm_i: number
  loudnorm_lra: number
  loudnorm_tp: number
  thumbnails_enabled: boolean
  scte35_pid_in_pmt: boolean
  scte35_pid: string
}

export interface Clip {
  start_timecode: string
  end_timecode: string
  clip_order?: number
}

export interface Job {
  id: number
  job_id: string
  type: JobType
  status: JobStatus
  name: string
  input_url: string
  input_type: string
  output_type: string
  output_destination: string
  s3_bucket: string | null
  s3_path: string | null
  s3_cloudfront_domain: string | null
  local_path: string | null
  mediapackage_url: string | null
  mediapackage_user: string | null
  mediapackage_password_set: boolean
  rtmp_output_url: string | null
  master_filename: string | null
  segment_length: number | null
  hls_playlist_type: string | null
  hls_flags: string | null
  hls_list_size: number | null
  preset: string | null
  loop_input: boolean
  subtitle_url: string | null
  subtitle_language: string | null
  esam_enabled: boolean | null
  esam_scc_xml: string | null
  esam_mcc_xml: string | null
  playback_url: string | null
  error_message: string | null
  started_at: string | null
  completed_at: string | null
  created_at: string | null
  progress_pct?: number | null
  loop_active?: boolean
  restart_count?: number
  /** The input on air, for a running channel with several. */
  input_name?: string | null
  /** VOD pipeline stage (QUEUED, TRANSCODING, PACKAGING_HLS, ... DONE). */
  stage?: string | null
  error_stage?: string | null
  options?: Partial<EncodeOptions & VodExtras> | null
  resolved?: {
    source?: Record<string, unknown>
    deinterlace?: boolean
    rungs?: { name: string; width: number; height: number; fps: string; gop_frames: number; codec: string; pix_fmt: string; bitrate?: number | null; crf?: number | null }[]
  } | null
  upload_retryable?: boolean
}

export interface JobDetail extends Job {
  variants: Variant[]
  clips: Clip[]
  /** The job exactly as submitted (follow-source values kept), when stored. */
  config?: Record<string, unknown> | null
}

export interface JobsPage {
  total: number
  page: number
  per_page: number
  jobs: Job[]
}

export interface Template {
  label: string
  variants: Variant[]
}
export type Templates = Record<string, Template>

export interface Av1Info {
  all: string[]
  available: string[] | null
  default: string
}

export interface ProbeInfo {
  format?: { container?: string; duration?: number; size_mb?: number }
  video?: { codec?: string; width?: number; height?: number; fps?: string; pix_fmt?: string }[]
  audio?: { codec?: string; channels?: number; sample_rate?: number }[]
}

export interface ValidationResult {
  valid: boolean
  message: string
  probe?: ProbeInfo | null
  /** Text tracks an HLS master lists. */
  tracks?: import('../lib/subtitles').InputTracks | null
}

export interface StartResult {
  message: string
  job_id?: string
  channel_id?: string
  status: string
  playback_url?: string
}

export interface HealthCheck {
  ok?: boolean
  detail?: string
  [key: string]: unknown
}

export interface HealthResponse {
  status: 'ok' | 'degraded'
  env: string
  degraded: string[]
  checks: Record<string, HealthCheck>
  running: { vod_running: number; vod_queued?: number; live_running: number }
  limits: { max_vod_jobs: number; max_live_channels: number }
  checked_at?: string
  /** Output destinations the forms may offer in this environment. */
  ui?: { vod_destinations: string[]; live_destinations: string[] }
}

// --- form state ------------------------------------------------------------------------

export interface VodInputForm {
  channel_name: string
  input_type: string
  input_url: string
  clips: Clip[]
  subtitle_url: string
  subtitle_language: string
}

export interface VodOutputForm {
  output_type: string
  output_destination: string
  s3_bucket: string
  s3_path: string
  s3_cloudfront_domain: string
  local_path: string
  master_filename: string
  segment_length: number
  hls_playlist_type: string
  hls_flags: string
  hls_list_size: number
  preset: string
}

export interface EsamForm {
  esam_enabled: boolean
  esam_scc_xml: string
  esam_mcc_xml: string
}

export interface LiveInputForm {
  channel_name: string
  input_type: string
  input_url: string
  loop_input: boolean
}

export interface LiveOutputForm {
  output_type: string
  output_destination: string
  s3_bucket: string
  s3_path: string
  s3_cloudfront_domain: string
  local_path: string
  mediapackage_url: string
  mediapackage_user: string
  /** Write-only: blank on an edit keeps the stored password. */
  mediapackage_password: string
  rtmp_output_url: string
  master_filename: string
  segment_length: number
  hls_list_size: number
  hls_flags: string
  preset: string
}

export type VodFormPayload = { name: string; variants: Variant[] } & VodInputForm & VodOutputForm &
  EsamForm & EncodeOptions & VodExtras
export type LiveFormPayload = { name: string; variants: Variant[]; ad_markers?: import('../lib/adMarkers').AdMarkers;
  captions?: import('../lib/captions').CaptionsForm; subtitles?: import('../lib/subtitles').SubtitlesForm; inputs?: import('../lib/inputs').LiveInput[]; default_input?: string; auto_switch?: boolean; overlays?: import('../lib/overlays').Overlay[]; overlays_on_air?: boolean } &
  LiveInputForm & LiveOutputForm & EncodeOptions

export interface VodPrefill {
  mode: 'clone'
  input: VodInputForm
  output: VodOutputForm
  variants: Variant[]
  esam: EsamForm
  options: EncodeOptions
  extras: VodExtras
}

export interface LivePrefill {
  mode: 'clone' | 'edit'
  jobId?: string
  wasRunning: boolean
  passwordSet: boolean
  input: LiveInputForm
  output: LiveOutputForm
  variants: Variant[]
  options: EncodeOptions
  adMarkers: import('../lib/adMarkers').AdMarkers
  captions: import('../lib/captions').CaptionsForm
  subtitles: import('../lib/subtitles').SubtitlesForm
  moreInputs: import('../lib/inputs').MoreInputs
}

/** What Validate found in the input, for "Follow source (…)" hints in the form. */
export interface SourceInfo {
  width?: number
  height?: number
  /** e.g. "29.97" */
  fps?: string
  pixFmt?: string
  sampleRate?: number
  channels?: number
  /** Seconds; 0 or absent when it has no known end. */
  duration?: number
}

/** GET /live/status/<id> for a channel running in this process. */
export interface LiveStatus {
  channel_id: string
  status: string
  started_at?: string
  restart_count?: number
  source_url?: string
  audio_url?: string | null
  selected_variant?: { resolution?: string | null; bandwidth?: number | null; frame_rate?: string | null; codecs?: string | null } | null
  ad_markers?: {
    input: string
    insertion: boolean
    in_break: boolean
    break: { event_id: number; source: string; duration: number | null } | null
    next_scheduled_in_s: number | null
    breaks_seen: number
  } | null
  /** Set when the channel was started with overlay slots. */
  overlays?: { items: import('../lib/overlays').LiveOverlay[] } | null
}
