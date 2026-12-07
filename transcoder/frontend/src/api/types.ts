/** Shapes the backend returns and accepts. Field names match the API exactly. */

export type JobType = 'VOD' | 'LIVE'
export type JobStatus = 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED' | 'STOPPED'

export interface Variant {
  width: number
  height: number
  video_codec: string
  video_bitrate: number
  framerate: string
  gop: number
  reference_frames?: number
  profile?: string
  level?: string
  audio_codec: string
  audio_bitrate: number
  sample_rate: number
  av1_preset?: number | null
  av1_segment_ext?: 'm4s' | 'mp4' | null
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
}

export interface JobDetail extends Job {
  variants: Variant[]
  clips: Clip[]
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
  video?: { codec?: string; width?: number; height?: number; fps?: string }[]
  audio?: { codec?: string; channels?: number; sample_rate?: number }[]
}

export interface ValidationResult {
  valid: boolean
  message: string
  probe?: ProbeInfo | null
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
  running: { vod_running: number; live_running: number }
  limits: { max_vod_jobs: number; max_live_channels: number }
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

export type VodFormPayload = { name: string; variants: Variant[] } & VodInputForm & VodOutputForm & EsamForm
export type LiveFormPayload = { name: string; variants: Variant[] } & LiveInputForm & LiveOutputForm

export interface VodPrefill {
  mode: 'clone'
  input: VodInputForm
  output: VodOutputForm
  variants: Variant[]
  esam: EsamForm
}

export interface LivePrefill {
  mode: 'clone' | 'edit'
  jobId?: string
  wasRunning: boolean
  passwordSet: boolean
  input: LiveInputForm
  output: LiveOutputForm
  variants: Variant[]
}
