/**
 * The Transcoder API.
 *
 * Every path is relative to the page's own base (`/transcoder/` → `/transcoder/api/...`), on the
 * same origin: nginx in production and the Vite proxy in development forward it to the
 * backend's `/api`. VITE_API_BASE overrides the base, e.g. a backend on another host.
 */

import type {
  Av1Info,
  HealthResponse,
  Job,
  JobDetail,
  JobType,
  JobsPage,
  LiveFormPayload,
  LiveStatus,
  StartResult,
  Templates,
  ValidationResult,
  VodFormPayload,
} from './types'

import type { InputCheck, LiveInput, LiveInputsStatus } from '../lib/inputs'
import type { LiveOverlay, Overlay, OverlayType } from '../lib/overlays'

const BASE_PATH = import.meta.env.BASE_URL.replace(/\/+$/, '')
export const API_BASE: string = (import.meta.env.VITE_API_BASE as string | undefined) || `${BASE_PATH}/api`

/**
 * The Self Serve login has lapsed or was never there: the server answered 401 and named the
 * portal's sign-in page. Returns where to go, or null when this is not such an answer.
 */
export function loginRedirect(status: number, body: unknown): string | null {
  if (status !== 401 || typeof body !== 'object' || body === null) return null
  const url = (body as { login_url?: unknown }).login_url
  return typeof url === 'string' && /^https?:\/\//.test(url) ? url : null
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message)
  }
}

async function request<T>(path: string, init?: RequestInit & { query?: Record<string, unknown> }): Promise<T> {
  let url = `${API_BASE}${path}`
  if (init?.query) {
    const params = new URLSearchParams()
    for (const [k, v] of Object.entries(init.query)) {
      if (v !== undefined && v !== null && v !== '') params.set(k, String(v))
    }
    const qs = params.toString()
    if (qs) url += `?${qs}`
  }
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 60_000)
  let response: Response
  try {
    response = await fetch(url, {
      ...init,
      signal: init?.signal ?? controller.signal,
      // A form upload sets its own content type (with the boundary).
      headers: init?.body instanceof FormData ? init.headers : { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
    })
  } catch (e) {
    throw new ApiError(
      (e as Error).name === 'AbortError'
        ? 'The server took too long to answer.'
        : 'The Transcoder API cannot be reached.',
      0,
    )
  } finally {
    window.clearTimeout(timer)
  }
  const text = await response.text()
  let body: unknown = null
  if (text) {
    try {
      body = JSON.parse(text)
    } catch {
      body = text
    }
  }
  if (!response.ok) {
    const login = loginRedirect(response.status, body)
    if (login) {
      window.location.href = login
      throw new ApiError('Your Self Serve session has ended. Redirecting to sign in…', 401)
    }
    const serverMessage =
      body && typeof body === 'object' && 'error' in body ? String((body as { error: unknown }).error) : ''
    throw new ApiError(serverMessage || `Request failed (HTTP ${response.status})`, response.status)
  }
  return body as T
}

const post = <T>(path: string, payload: unknown) =>
  request<T>(path, { method: 'POST', body: JSON.stringify(payload) })

export const api = {
  // --- common ---
  health: () => request<HealthResponse>('/health'),
  templates: () => request<Templates>('/templates'),
  av1Encoders: () => request<Av1Info>('/av1-encoders'),
  advancedOptions: () =>
    request<{ vod: import('../lib/advanced').AdvancedField[]; live: import('../lib/advanced').AdvancedField[] }>('/options/advanced'),
  listJobs: (query: { page?: number; per_page?: number; type?: string; status?: string }) =>
    request<JobsPage>('/jobs', { query }),
  jobsSummary: () =>
    request<{ by_status: Record<string, number>; by_type: Record<JobType, Record<string, number>>; vod_running: number; vod_queued: number; live_running: number }>(
      '/jobs/summary'),
  getJob: (jobId: string) => request<JobDetail>(`/jobs/${encodeURIComponent(jobId)}`),
  getJobLogs: (jobId: string, tail = 300, type: 'job' | 'ffmpeg' | 'error' = 'job') =>
    request<{ job_id: string; logs: string }>(`/jobs/${encodeURIComponent(jobId)}/logs`, { query: { tail, type } }),
  deleteJob: (jobId: string) =>
    request<{ message: string }>(`/jobs/${encodeURIComponent(jobId)}`, { method: 'DELETE' }),

  // --- overlays ---
  overlayTypes: () => request<{ types: OverlayType[]; max_overlays: number; live_lead_s: number }>('/overlays/types'),
  uploadOverlayImage: (type: string, file: File) => {
    const body = new FormData()
    body.set('type', type)
    body.set('file', file)
    return request<{ id: string; width: number; height: number }>('/overlays/assets', { method: 'POST', body })
  },
  addOverlayImageUrl: (type: string, url: string) => post<{ id: string; width: number; height: number }>('/overlays/assets', { type, url }),
  /** A JPEG of how the overlay looks; `body` is the JSON request. */
  overlayPreview: async (body: string): Promise<Blob> => {
    const r = await fetch(`${API_BASE}/overlays/preview`, {
      method: 'POST', body, headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
    })
    if (r.ok) return r.blob()
    const err = await r.json().catch(() => null)
    throw new ApiError(err?.error ?? 'No preview', r.status)
  },
  getLiveOverlays: (id: string) => request<{ items: LiveOverlay[]; lead_s: number }>(`/live/${encodeURIComponent(id)}/overlays`),
  setLiveOverlays: (id: string, overlays: Overlay[]) =>
    request<{ items: LiveOverlay[]; lead_s: number }>(`/live/${encodeURIComponent(id)}/overlays`, { method: 'PUT', body: JSON.stringify({ overlays }) }),

  // --- VOD ---
  validateVodInput: (url: string) => post<ValidationResult>('/vod/validate-input', { url }),
  startVod: (payload: VodFormPayload) => post<StartResult>('/vod/start', payload),
  stopVod: (jobId: string) => post<{ message: string }>('/vod/stop', { job_id: jobId }),
  /** Publishes the package a failed upload left on the server, without transcoding again. */
  retryUpload: (jobId: string) => post<{ message: string }>(`/vod/${encodeURIComponent(jobId)}/retry-upload`, {}),

  // --- Live ---
  getLiveInputs: (id: string) => request<LiveInputsStatus>(`/live/${encodeURIComponent(id)}/inputs`),
  setLiveInputs: (id: string, body: { inputs: LiveInput[]; default_input: string; auto_switch: boolean }) =>
    request<LiveInputsStatus>(`/live/${encodeURIComponent(id)}/inputs`, { method: 'PUT', body: JSON.stringify(body) }),
  switchLiveInput: (id: string, body: { input: string } | { cancel: true }) =>
    post<LiveInputsStatus>(`/live/${encodeURIComponent(id)}/inputs/switch`, body),
  checkLiveInput: (url: string, type: string) => post<InputCheck>('/live/inputs/check', { url, type }),
  validateLiveInput: (url: string) => post<ValidationResult>('/live/validate-input', { url }),
  startLive: (payload: LiveFormPayload) => post<StartResult>('/live/start', payload),
  /** Updates an EXISTING channel in place (same channel_id) — never creates a duplicate. */
  updateLive: (payload: LiveFormPayload & { channel_id: string; auto_start?: boolean }) =>
    post<StartResult & { was_running: boolean }>('/live/update', payload),
  /** Starts a stopped channel again with its saved settings. */
  startChannel: (channelId: string) => post<StartResult>(`/live/${encodeURIComponent(channelId)}/start`, {}),
  stopLive: (channelId: string) => post<{ message: string }>('/live/stop', { channel_id: channelId }),
  liveStatus: (channelId: string) => request<LiveStatus>(`/live/status/${encodeURIComponent(channelId)}`),
  /** Starts ('out') or ends ('in') an ad break on the next segment. */
  liveCue: (channelId: string, action: 'out' | 'in', duration?: number) =>
    post<{ message: string; event_id: number }>(`/live/${encodeURIComponent(channelId)}/cue`,
      duration ? { action, duration } : { action }),
}

export type { Job }
