import { describe, expect, it } from 'vitest'
import type { JobDetail } from '../api/types'
import { buildCopyConfig, buildLivePrefill, buildVodPrefill, TIMECODE } from './prefill'

const base: JobDetail = {
  id: 1, job_id: 'abc-123', type: 'LIVE', status: 'RUNNING', name: 'News',
  input_url: 'https://cdn.example.com/master.m3u8', input_type: 'hls', output_type: 'hls',
  output_destination: 'mediapackage', s3_bucket: null, s3_path: null, s3_cloudfront_domain: null,
  local_path: null, mediapackage_url: 'https://mp.example.com/in', mediapackage_user: 'u',
  mediapackage_password_set: true, rtmp_output_url: null, master_filename: 'live',
  segment_length: 4, hls_playlist_type: null, hls_flags: 'delete_segments+append_list',
  hls_list_size: 6, preset: 'veryfast', loop_input: true, subtitle_url: null,
  subtitle_language: null, esam_enabled: false, esam_scc_xml: null, esam_mcc_xml: null,
  playback_url: null, error_message: null, started_at: null, completed_at: null, created_at: null,
  variants: [{ width: 1280, height: 720, video_codec: 'libsvtav1', video_bitrate: 2_000_000,
    framerate: '25', gop: 50, audio_codec: 'aac', audio_bitrate: 128_000, sample_rate: 48_000,
    av1_preset: 8, av1_segment_ext: 'mp4' }],
  clips: [],
}

describe('buildLivePrefill', () => {
  it('binds Edit to the same job id and keeps the running state', () => {
    const p = buildLivePrefill(base, 'edit')
    expect(p.mode).toBe('edit')
    expect(p.jobId).toBe('abc-123')
    expect(p.wasRunning).toBe(true)
  })

  it('never binds a job id on Clone', () => {
    expect(buildLivePrefill(base, 'clone').jobId).toBeUndefined()
  })

  it('normalises enum casing and carries loop + AV1 settings', () => {
    const p = buildLivePrefill(base, 'edit')
    expect(p.input.input_type).toBe('HLS')
    expect(p.output.output_destination).toBe('MEDIAPACKAGE')
    expect(p.input.loop_input).toBe(true)
    expect(p.variants[0]).toMatchObject({ video_codec: 'libsvtav1', av1_preset: 8, av1_segment_ext: 'mp4' })
  })

  it('starts the write-only password blank but remembers one is stored', () => {
    const p = buildLivePrefill(base, 'edit')
    expect(p.output.mediapackage_password).toBe('')
    expect(p.passwordSet).toBe(true)
  })
})

describe('buildVodPrefill', () => {
  it('fills defaults for missing values and keeps clips', () => {
    const p = buildVodPrefill({
      ...base, type: 'VOD', status: 'COMPLETED', segment_length: null, hls_list_size: null,
      clips: [{ start_timecode: '00:00:10:00', end_timecode: '00:01:00:00', clip_order: 0 }],
    })
    expect(p.output.segment_length).toBe(6)
    expect(p.output.hls_list_size).toBe(0)
    expect(p.input.clips).toHaveLength(1)
  })
})

describe('buildCopyConfig', () => {
  it('reproduces the job without any password field', () => {
    const cfg = buildCopyConfig(base)
    expect(cfg.loop_input).toBe(true)
    expect(cfg.mediapackage_url).toBe('https://mp.example.com/in')
    expect(JSON.stringify(cfg)).not.toContain('password')
  })
})

describe('TIMECODE', () => {
  it('accepts non-drop and drop-frame timecodes', () => {
    expect(TIMECODE.test('00:01:00:00')).toBe(true)
    expect(TIMECODE.test('00:01:00;02')).toBe(true)
    expect(TIMECODE.test('1:00:00')).toBe(false)
  })
})

describe('Clone keeps follow-source and picture & sound options', () => {
  it('prefers the submitted config over the stored columns', () => {
    const p = buildVodPrefill({
      ...base, type: 'VOD', status: 'COMPLETED',
      options: { deinterlace: 'never', loudnorm_enabled: true, loudnorm_i: -24, scte35_pid: '500' },
      config: {
        variants: [{ resolution: 'source', video_codec: 'libx265', rate_control: 'crf', crf: 27,
          maxrate: 3_000_000, framerate: 'half', audio_codec: 'aac', audio_bitrate: 160_000 }],
        color: 'bt709',
      },
    })
    expect(p.variants[0]).toMatchObject({ resolution: 'source', width: null, framerate: 'half', rate_control: 'crf', crf: 27 })
    expect(p.options).toMatchObject({ deinterlace: 'never', color: 'bt709', audio_sample_rate: 'source' })
    expect(p.extras).toMatchObject({ loudnorm_enabled: true, loudnorm_i: -24, scte35_pid: '500', scte35_pid_in_pmt: true })
  })

  it('copies the options into Copy config', () => {
    const cfg = buildCopyConfig({ ...base, options: { deinterlace: 'always' } })
    expect(cfg.deinterlace).toBe('always')
  })
})
