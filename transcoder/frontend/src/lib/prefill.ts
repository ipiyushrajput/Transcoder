/**
 * Form defaults, option lists and the job → form conversions behind Clone, Edit and Copy config.
 * Pure functions, so they are unit-tested (prefill.test.ts).
 */
import { adMarkersFrom } from './adMarkers'
import { captionsFrom } from './captions'
import { subtitlesFrom } from './subtitles'
import { inputsFrom, NO_MORE_INPUTS } from './inputs'

import type {
  EncodeOptions,
  EsamForm,
  JobDetail,
  LiveInputForm,
  LiveOutputForm,
  LivePrefill,
  Variant,
  VodInputForm,
  VodOutputForm,
  VodExtras,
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
  // S3 is allowed in every environment; the server directory only on a developer's machine.
  output_destination: 'S3',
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
  output_destination: 'S3',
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
  rate_control: 'cbr',
  video_bitrate: 2_000_000,
  crf: null,
  maxrate: null,
  bufsize: null,
  framerate: 'source',
  gop_seconds: 'source',
  reference_frames: 4,
  profile: 'auto',
  level: 'auto',
  preset: '',
  threads: 0,
  video_format: 'source',
  extra_params: '',
  audio_codec: 'aac',
  audio_bitrate: 128_000,
}

export const LIVE_DEFAULT_VARIANT: Variant = {
  ...VOD_DEFAULT_VARIANT,
  reference_frames: 2,
}

/** Job-level picture & sound: follow the source wherever it can. */
export const DEFAULT_ENCODE_OPTIONS: EncodeOptions = {
  deinterlace: 'auto',
  aspect_mode: 'pad',
  output_aspect: 'rung',
  color: 'source',
  audio_sample_rate: 'source',
  audio_channels: 'source',
}

export const DEFAULT_VOD_EXTRAS: VodExtras = {
  loudnorm_enabled: false,
  loudnorm_i: -23,
  loudnorm_lra: 7,
  loudnorm_tp: -2,
  thumbnails_enabled: false,
  scte35_pid_in_pmt: true,
  scte35_pid: '0x1F4',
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
export const PROFILES: Record<string, { value: string; label: string }[]> = {
  libx264: [o('auto', 'Auto'), o('baseline', 'Baseline'), o('main', 'Main'), o('high', 'High'), o('high10', 'High 10 (10-bit)')],
  libx265: [o('auto', 'Auto'), o('main', 'Main'), o('main10', 'Main 10 (10-bit)')],
}
export const LEVELS = [o('auto', 'Auto'), ...['3.0', '3.1', '3.2', '4.0', '4.1', '4.2', '5.0', '5.1', '5.2'].map((l) => o(l))]
export const GOP_SECONDS = [1, 2, 4, 6].map((g) => o(String(g), `${g} s`))
export const VIDEO_FORMATS = [
  o('source', 'Follow source'),
  o('yuv420p', '8-bit 4:2:0 · TV range'),
  o('yuvj420p', '8-bit 4:2:0 · full range'),
  o('yuv420p10le', '10-bit 4:2:0 · TV range'),
  o('yuvj420p10le', '10-bit 4:2:0 · full range'),
]
export const DEINTERLACE_MODES = [
  o('auto', 'Auto'),
  o('always', 'Always'),
  o('never', 'Never'),
]
export const ASPECT_MODES = [
  o('pad', 'Fit + pad (letterbox / pillarbox)'),
  o('crop', 'Fill + crop'),
  o('stretch', 'Stretch to the box'),
]
export const OUTPUT_ASPECTS = [
  o('rung', 'As set per rendition'),
  o('source', 'Follow source'),
  o('16:9', '16:9'),
  o('4:3', '4:3'),
  o('21:9', '21:9'),
  o('custom', 'Custom…'),
]
export const COLORS = [
  o('source', 'Follow source'),
  o('bt709', 'BT.709 (HD SDR)'),
  o('bt601', 'BT.601 (SD)'),
  o('bt2020', 'BT.2020'),
  o('none', 'Untagged'),
]
export const AUDIO_SAMPLE_RATES = [o('source', 'Follow source'), o('44100', '44.1 kHz'), o('48000', '48 kHz')]
export const AUDIO_CHANNELS = [
  o('source', 'Follow source'),
  o('1', 'Mono'),
  o('2', 'Stereo (downmix)'),
  o('6', '5.1'),
]
export const REFS = [1, 2, 3, 4, 5, 6].map((r) => ({ value: r, label: String(r) }))
export const AUDIO_BITRATES = [64, 96, 112, 128, 160, 192, 224, 256, 320].map((k) => ({
  value: k * 1000, label: `${k} kbps`,
}))
export const SAMPLE_RATES = [32000, 44100, 48000].map((s) => ({ value: s, label: `${s} Hz` }))

// --- conversions -------------------------------------------------------------------------------

/** A stored or template rendition as form state: follow-source values kept literally. */
export function cleanVariant(v: Variant): Variant {
  const source = v.resolution === 'source' || (v.width as unknown) === 'source' || (v.height as unknown) === 'source'
  const out: Variant = {
    ...VOD_DEFAULT_VARIANT,
    width: source ? null : v.width,
    height: source ? null : v.height,
    video_codec: v.video_codec ?? 'libx264',
    rate_control: v.rate_control ?? 'cbr',
    video_bitrate: v.video_bitrate ?? null,
    crf: v.crf ?? null,
    maxrate: v.maxrate ?? null,
    bufsize: v.bufsize ?? null,
    framerate: v.framerate === undefined || v.framerate === null || v.framerate === '' ? 'source' : String(v.framerate),
    gop_seconds: v.gop_seconds ?? 'source',
    reference_frames: v.reference_frames ?? 4,
    profile: v.profile || 'auto',
    level: v.level || 'auto',
    preset: v.preset ?? '',
    threads: v.threads ?? 0,
    video_format: v.video_format ?? 'source',
    extra_params: v.extra_params ?? '',
    audio_codec: v.audio_codec ?? 'aac',
    audio_bitrate: v.audio_bitrate ?? 128_000,
    av1_preset: v.av1_preset ?? null,
    av1_segment_ext: v.av1_segment_ext ?? null,
  }
  if (source) out.resolution = 'source'
  return out
}

/** Job-level options from a job's stored options (or its submitted config). */
export function encodeOptionsFrom(o: Record<string, unknown> | null | undefined): EncodeOptions {
  const d = DEFAULT_ENCODE_OPTIONS
  const s = (k: keyof EncodeOptions) => (o && o[k] !== undefined && o[k] !== null ? String(o[k]) : d[k])
  return {
    deinterlace: s('deinterlace') as EncodeOptions['deinterlace'],
    aspect_mode: s('aspect_mode') as EncodeOptions['aspect_mode'],
    output_aspect: s('output_aspect'),
    color: s('color'),
    audio_sample_rate: s('audio_sample_rate'),
    audio_channels: s('audio_channels'),
  }
}

export function vodExtrasFrom(o: Record<string, unknown> | null | undefined): VodExtras {
  const d = DEFAULT_VOD_EXTRAS
  const get = <K extends keyof VodExtras>(k: K): VodExtras[K] =>
    (o && o[k] !== undefined && o[k] !== null ? o[k] : d[k]) as VodExtras[K]
  return {
    loudnorm_enabled: !!get('loudnorm_enabled'),
    loudnorm_i: Number(get('loudnorm_i')),
    loudnorm_lra: Number(get('loudnorm_lra')),
    loudnorm_tp: Number(get('loudnorm_tp')),
    thumbnails_enabled: !!get('thumbnails_enabled'),
    scte35_pid_in_pmt: get('scte35_pid_in_pmt') !== false,
    scte35_pid: String(get('scte35_pid')),
  }
}

const str = (v: string | null | undefined, fallback = '') => v ?? fallback
const num = (v: number | null | undefined, fallback: number) =>
  v === null || v === undefined || Number.isNaN(v) ? fallback : v

/** A VOD job → a new VOD form (Clone). Follow-source values are kept, not the resolved ones. */
export function buildVodPrefill(job: JobDetail): VodPrefill {
  const d = VOD_DEFAULT_OUTPUT
  const cfg = (job.config ?? null) as Record<string, unknown> | null
  const opts = { ...(job.options ?? {}), ...(cfg ?? {}) } as Record<string, unknown>
  const variants = (cfg?.variants as Variant[] | undefined) ?? job.variants ?? []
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
    variants: variants.map(cleanVariant),
    esam: {
      esam_enabled: !!job.esam_enabled,
      esam_scc_xml: str(job.esam_scc_xml),
      esam_mcc_xml: str(job.esam_mcc_xml),
    },
    options: encodeOptionsFrom(opts),
    extras: vodExtrasFrom(opts),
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
  const several = inputsFrom(job.options)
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
      ...several?.first,
    },
    moreInputs: several?.more ?? NO_MORE_INPUTS,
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
    options: encodeOptionsFrom(job.options as Record<string, unknown> | null),
    adMarkers: adMarkersFrom((job.options as Record<string, unknown> | null)?.ad_markers),
    captions: captionsFrom((job.options as Record<string, unknown> | null)?.captions),
    subtitles: subtitlesFrom((job.options as Record<string, unknown> | null)?.subtitles),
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
    ...(job.options ?? {}),
    variants: ((job.config?.variants as Variant[] | undefined) ?? job.variants ?? []).map(cleanVariant),
  }
  if (job.s3_bucket) Object.assign(base, { s3_bucket: job.s3_bucket, s3_path: job.s3_path, s3_cloudfront_domain: job.s3_cloudfront_domain })
  if (job.local_path) base.local_path = job.local_path
  if (job.mediapackage_url) Object.assign(base, { mediapackage_url: job.mediapackage_url, mediapackage_user: job.mediapackage_user })
  if (job.rtmp_output_url) base.rtmp_output_url = job.rtmp_output_url
  if (job.type === 'LIVE') base.loop_input = !!job.loop_input
  delete base.active_input
  if (job.subtitle_url) Object.assign(base, { subtitle_url: job.subtitle_url, subtitle_language: job.subtitle_language })
  if (job.clips?.length) base.clips = job.clips.map((c) => ({ start_timecode: c.start_timecode, end_timecode: c.end_timecode, clip_order: c.clip_order }))
  if (job.esam_enabled) Object.assign(base, { esam_enabled: true, esam_scc_xml: job.esam_scc_xml, esam_mcc_xml: job.esam_mcc_xml })
  return base
}

export const TIMECODE = /^\d{2}:\d{2}:\d{2}[:;]\d{2}$/
