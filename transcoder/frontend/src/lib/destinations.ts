/**
 * The output destinations this environment allows (from /api/health). Outside local, nothing
 * is written to the server: VOD goes to S3, Live to S3 or MediaPackage.
 */

import { useQuery } from '@tanstack/react-query'
import { useEffect } from 'react'
import { api } from '../api/client'

const FALLBACK = { vod: ['S3'], live: ['S3', 'MEDIAPACKAGE'] }

export function useAllowedDestinations(kind: 'vod' | 'live'): string[] {
  const health = useQuery({ queryKey: ['health'], queryFn: api.health, staleTime: 60_000 })
  const ui = health.data?.ui
  if (!ui) return health.isLoading ? [] : FALLBACK[kind]
  return kind === 'vod' ? ui.vod_destinations : ui.live_destinations
}

/** Moves a form off a destination this environment does not allow. */
export function useKeepDestinationAllowed(
  allowed: string[],
  current: string,
  set: (dest: string) => void,
): void {
  useEffect(() => {
    if (allowed.length && !allowed.includes(current)) set(allowed[0])
  }, [allowed, current, set])
}
