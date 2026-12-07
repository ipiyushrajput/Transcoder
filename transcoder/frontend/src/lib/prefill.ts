/**
 * Form defaults, option lists and the job → form conversions behind Clone, Edit and Copy config.
 * Pure functions, so they are unit-tested (prefill.test.ts).
 */

import type {
  EsamForm,
  JobDetail,
  LiveInputForm,
  LiveOutputForm,
  LivePrefill,
  Variant,
  VodInputForm,
  VodOutputForm,
  VodPrefill,
} from '../api/types'

// --- defaults -----------------------------------------------------------------------------

export const VOD_DEFAULT_INPUT: VodInputForm = {
  channel_name: '',
  input_type: 'FILE',
  input_url: '',
  clips: [],
  subtitle_url: '',
  subtitle_language: 'en',
}

export const VOD_DEFAULT_OUTPUT: VodOutputForm = {
  output_type: 'HLS',
  output_destination: 'LOCAL',
  s3_bucket: '',
  s3_path: '',
  s3_cloudfront_domain: '',
  local_path: '',
  master_filename: 'master',
  segment_length: 6,
  hls_playlist_type: 'vod',
  hls_flags: 'independent_segments',
  hls_list_size: 0,
  preset: 'medium',
}

export const DEFAULT_ESAM: EsamForm = { esam_enabled: false, esam_scc_xml: '', esam_mcc_xml: '' }

export const LIVE_DEFAULT_INPUT: LiveInputForm = {
  channel_name: '',
  input_type: 'RTMP',
  input_url: '',
  loop_input: false,
}

export const LIVE_DEFAULT_OUTPUT: LiveOutputForm = {
  output_type: 'HLS',
  output_destination: 'LOCAL',
  s3_bucket: '',
  s3_path: '',
  s3_cloudfront_domain: '',
  local_path: '',
  mediapackage_url: '',
  mediapackage_user: '',
  mediapackage_password: '',
  rtmp_output_url: '',
  master_filename: 'live',
  segment_length: 4,
  hls_list_size: 6,
  hls_flags: 'delete_segments+append_list',
  preset: 'veryfast',
}

export const VOD_DEFAULT_VARIANT: Variant = {
  width: 1280,
  height: 720,
  video_codec: 'libx264',
  video_bitrate: 2_000_000,
  framerate: '25',
  gop: 60,
  reference_frames: 4,
  profile: 'main',
  level: '4.1',
  audio_codec: 'aac',
  audio_bitrate: 128_000,
  sample_rate: 48_000,
}

export const LIVE_DEFAULT_VARIANT: Variant = {
  ...VOD_DEFAULT_VARIANT,
  framerate: '30',
  reference_frames: 2,
}

// --- option lists ---------------------------------------------------------------------------

const o = (value: string, label = value) => ({ value, label })

export const VOD_INPUT_TYPES = [
  o('FILE', 'File (MP4/MOV/MXF)'),
  o('HLS', 'HLS stream (.m3u8)'),
  o('HTTP', 'HTTP(S) URL'),
  o('S3', 'Amazon S3'),
]

export const LIVE_INPUT_TYPES = [
  o('RTMP', 'RTMP (rtmp://)'),
  o('SRT', 'SRT (srt://)'),
  o('HLS', 'HLS stream (.m3u8)'),
  o('HTTP', 'HTTP(S) URL'),
  o('FILE', 'File (MP4/MOV)'),
]

export const INPUT_PLACEHOLDERS: Record<string, string> = {
  RTMP: 'rtmp://live.example.com/app/stream-key',
  SRT: 'srt://live.example.com:9000?streamid=your-key',
  HLS: 'https://cdn.example.com/stream/master.m3u8',
  HTTP: 'https://cdn.example.com/video.mp4',
  FILE: 'https://cdn.example.com/video.mp4',
  S3: 's3://bucket/key.mp4',
}

export const SUBTITLE_LANGUAGES = [
  o('en', 'English'), o('es', 'Spanish'), o('fr', 'French'), o('de', 'German'),
  o('pt', 'Portuguese'), o('ja', 'Japanese'), o('ko', 'Korean'), o('zh', 'Chinese'),
]

export const VOD_HLS_PLAYLIST_TYPES = [
  o('vod', 'VOD (complete playlist)'),
  o('event', 'EVENT (growing playlist)'),
  o('live', 'LIVE (rolling window)'),
]

export const VOD_HLS_FLAGS = [
  o('independent_segments'), o('delete_segments'), o('append_list'), o('single_file'),
  o('program_date_time'),
]

export const LIVE_HLS_FLAGS = [
  o('delete_segments+append_list', 'delete_segments + append_list (live)'),
  o('delete_segments'), o('append_list'), o('independent_segments', 'independent_segments (DVR)'),
]

export const VOD_PRESETS = [
  o('ultrafast', 'Ultra fast'), o('superfast', 'Super fast'), o('veryfast', 'Very fast'),
  o('faster', 'Faster'), o('fast', 'Fast'), o('medium', 'Medium (recommended)'),
  o('slow', 'Slow'), o('slower', 'Slower'), o('veryslow', 'Very slow (best quality)'),
]

export const LIVE_PRESETS = [
  o('ultrafast', 'Ultra fast (lowest latency)'), o('superfast', 'Super fast'),
  o('veryfast', 'Very fast (recommended for live)'), o('faster', 'Faster'), o('fast', 'Fast'),
  o('medium', 'Medium'),
]

export const RESOLUTIONS = {
  vod: [
    o('3840x2160', '4K · 3840×2160'), o('2560x1440', 'QHD · 2560×1440'),
    o('1920x1080', 'FHD · 1920×1080'), o('1280x720', 'HD · 1280×720'),
    o('960x540', 'qHD · 960×540'), o('640x360', 'SD · 640×360'), o('426x240', '240p · 426×240'),
  ],
  live: [
    o('1920x1080', 'FHD · 1920×1080'), o('1280x720', 'HD · 1280×720'),
    o('960x540', 'qHD · 960×540'), o('640x360', 'SD · 640×360'), o('426x240', '240p · 426×240'),
  ],
}

export const VIDEO_CODECS = [o('libx264', 'H.264 (AVC)'), o('libx265', 'H.265 (HEVC)'), o('av1', 'AV1 (royalty-free)')]

export const AUDIO_CODECS = {
  vod: [o('aac', 'AAC'), o('mp2', 'MP2'), o('ac3', 'Dolby AC-3'), o('eac3', 'Dolby E-AC-3')],
  live: [o('aac', 'AAC'), o('mp2', 'MP2'), o('ac3', 'Dolby AC-3')],
}

export const FRAMERATES = ['23.976', '24', '25', '29.97', '30', '50', '59.94', '60'].map((f) => o(f, `${f} fps`))
export const PROFILES = ['baseline', 'main', 'high'].map((p) => o(p))
export const LEVELS = ['3.0', '3.1', '3.2', '4.0', '4.1', '5.0', '5.1'].map((l) => o(l))
export const GOPS = [25, 30, 48, 50, 60, 75, 90, 100, 120].map((g) => ({ value: g, label: `${g} frames` }))
export const REFS = [1, 2, 3, 4, 5, 6].map((r) => ({ value: r, label: String(r) }))
export const AUDIO_BITRATES = [64, 96, 112, 128, 160, 192, 224, 256, 320].map((k) => ({
  value: k * 1000, label: `${k} kbps`,
}))
export const SAMPLE_RATES = [32000, 44100, 48000].map((s) => ({ value: s, label: `${s} Hz` }))

// --- conversions -------------------------------------------------------------------------------

function cleanVariant(v: Variant): Variant {
  return {
    width: v.width, height: v.height,
    video_codec: v.video_codec, video_bitrate: v.video_bitrate,
    framerate: String(v.framerate ?? ''), gop: v.gop, reference_frames: v.reference_frames,
    profile: v.profile, level: v.level,
    audio_codec: v.audio_codec, audio_bitrate: v.audio_bitrate, sample_rate: v.sample_rate,
    av1_preset: v.av1_preset ?? null, av1_segment_ext: v.av1_segment_ext ?? null,
  }
}

const str = (v: string | null | undefined, fallback = '') => v ?? fallback
const num = (v: number | null | undefined, fallback: number) =>
  v === null || v === undefined || Number.isNaN(v) ? fallback : v

/** A VOD job → a new VOD form (Clone). */
export function buildVodPrefill(job: JobDetail): VodPrefill {
  const d = VOD_DEFAULT_OUTPUT
  return {
    mode: 'clone',
    input: {
      channel_name: str(job.name),
      input_type: str(job.input_type, 'FILE').toUpperCase(),
      input_url: str(job.input_url),
      clips: (job.clips ?? []).map((c) => ({
        start_timecode: c.start_timecode, end_timecode: c.end_timecode, clip_order: c.clip_order,
      })),
      subtitle_url: str(job.subtitle_url),
      subtitle_language: str(job.subtitle_language, 'en'),
    },
    output: {
      output_type: str(job.output_type, d.output_type).toUpperCase(),
      output_destination: str(job.output_destination, d.output_destination).toUpperCase(),
      s3_bucket: str(job.s3_bucket),
      s3_path: str(job.s3_path),
      s3_cloudfront_domain: str(job.s3_cloudfront_domain),
      local_path: str(job.local_path),
      master_filename: str(job.master_filename, d.master_filename),
      segment_length: num(job.segment_length, d.segment_length),
      hls_playlist_type: str(job.hls_playlist_type, d.hls_playlist_type),
      hls_flags: str(job.hls_flags, d.hls_flags),
      hls_list_size: num(job.hls_list_size, d.hls_list_size),
      preset: str(job.preset, d.preset),
    },
    variants: (job.variants ?? []).map(cleanVariant),
    esam: {
      esam_enabled: !!job.esam_enabled,
      esam_scc_xml: str(job.esam_scc_xml),
      esam_mcc_xml: str(job.esam_mcc_xml),
    },
  }
}

/**
 * A live job → the Live form. `edit` binds the form to this job id (saving updates it in
 * place); `clone` seeds a new channel. The MediaPackage password is write-only: it never
 * comes back from the API, so it starts blank. On an edit, blank keeps the stored one; a
 * clone has to be given it again.
 */
export function buildLivePrefill(job: JobDetail, mode: 'clone' | 'edit' = 'clone'): LivePrefill {
  const d = LIVE_DEFAULT_OUTPUT
  return {
    mode,
    jobId: mode === 'edit' ? job.job_id : undefined,
    wasRunning: job.status === 'RUNNING',
    passwordSet: !!job.mediapackage_password_set,
    input: {
      channel_name: str(job.name),
      input_type: str(job.input_type, 'RTMP').toUpperCase(),
      input_url: str(job.input_url),
      loop_input: !!job.loop_input,
    },
    output: {
      output_type: str(job.output_type, d.output_type).toUpperCase(),
      output_destination: str(job.output_destination, d.output_destination).toUpperCase(),
      s3_bucket: str(job.s3_bucket),
      s3_path: str(job.s3_path),
      s3_cloudfront_domain: str(job.s3_cloudfront_domain),
      local_path: str(job.local_path),
      mediapackage_url: str(job.mediapackage_url),
      mediapackage_user: str(job.mediapackage_user),
      mediapackage_password: '',
      rtmp_output_url: str(job.rtmp_output_url),
      master_filename: str(job.master_filename, d.master_filename),
      segment_length: num(job.segment_length, d.segment_length),
      hls_list_size: num(job.hls_list_size, d.hls_list_size),
      hls_flags: str(job.hls_flags, d.hls_flags),
      preset: str(job.preset, d.preset),
    },
    variants: (job.variants ?? []).map(cleanVariant),
  }
}

/**
 * The job as a start request (Copy config): everything needed to reproduce it, and only the
 * fields that apply. Never includes a password — the API does not return one.
 */
export function buildCopyConfig(job: JobDetail): Record<string, unknown> {
  const base: Record<string, unknown> = {
    name: job.name,
    input_type: job.input_type,
    input_url: job.input_url,
    output_type: job.output_type,
    output_destination: job.output_destination,
    master_filename: job.master_filename,
    segment_length: job.segment_length,
    hls_playlist_type: job.hls_playlist_type,
    hls_flags: job.hls_flags,
    hls_list_size: job.hls_list_size,
    preset: job.preset,
    variants: (job.variants ?? []).map(cleanVariant),
  }
  if (job.s3_bucket) Object.assign(base, { s3_bucket: job.s3_bucket, s3_path: job.s3_path, s3_cloudfront_domain: job.s3_cloudfront_domain })
  if (job.local_path) base.local_path = job.local_path
  if (job.mediapackage_url) Object.assign(base, { mediapackage_url: job.mediapackage_url, mediapackage_user: job.mediapackage_user })
  if (job.rtmp_output_url) base.rtmp_output_url = job.rtmp_output_url
  if (job.type === 'LIVE') base.loop_input = !!job.loop_input
  if (job.subtitle_url) Object.assign(base, { subtitle_url: job.subtitle_url, subtitle_language: job.subtitle_language })
  if (job.clips?.length) base.clips = job.clips.map((c) => ({ start_timecode: c.start_timecode, end_timecode: c.end_timecode, clip_order: c.clip_order }))
  if (job.esam_enabled) Object.assign(base, { esam_enabled: true, esam_scc_xml: job.esam_scc_xml, esam_mcc_xml: job.esam_mcc_xml })
  return base
}

export const TIMECODE = /^\d{2}:\d{2}:\d{2}[:;]\d{2}$/
