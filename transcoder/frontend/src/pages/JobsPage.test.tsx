import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import type { Job } from '../api/types'
import { ProgressCell } from './JobsPage'

const job = (over: Partial<Job>): Job => ({
  id: 1, job_id: 'j', type: 'LIVE', status: 'RUNNING', name: 'n', input_url: '', input_type: '',
  output_type: 'HLS', output_destination: 'LOCAL', s3_bucket: null, s3_path: null,
  s3_cloudfront_domain: null, local_path: null, mediapackage_url: null, mediapackage_user: null,
  mediapackage_password_set: false, rtmp_output_url: null, master_filename: null,
  segment_length: null, hls_playlist_type: null, hls_flags: null, hls_list_size: null,
  preset: null, loop_input: false, subtitle_url: null, subtitle_language: null,
  esam_enabled: null, esam_scc_xml: null, esam_mcc_xml: null, playback_url: null,
  error_message: null, started_at: '2026-12-07T10:00:00', completed_at: null,
  created_at: null, ...over,
})

describe('ProgressCell', () => {
  const now = Date.parse('2026-12-07T11:01:01Z')

  it('shows In progress with uptime — not a progress bar — for a running live channel', () => {
    const html = renderToStaticMarkup(<ProgressCell job={job({ loop_active: true })} now={now} />)
    expect(html).toContain('In progress')
    expect(html).toContain('Uptime 01:01:01')
    expect(html).toContain('Loop')
    expect(html).not.toContain('role="progressbar"')
  })

  it('shows a percentage bar for a running VOD job', () => {
    const html = renderToStaticMarkup(<ProgressCell job={job({ type: 'VOD', progress_pct: 42 })} now={now} />)
    expect(html).toContain('role="progressbar"')
    expect(html).toContain('42%')
  })

  it('labels a finished live channel with time on air, VOD with transcode duration', () => {
    const live = renderToStaticMarkup(<ProgressCell job={job({ status: 'STOPPED', completed_at: '2026-12-07T10:30:00' })} />)
    expect(live).toContain('On air for')
    expect(live).toContain('00:30:00')
    const vod = renderToStaticMarkup(<ProgressCell job={job({ type: 'VOD', status: 'COMPLETED', completed_at: '2026-12-07T10:00:05' })} />)
    expect(vod).toContain('Transcode duration')
  })
})
