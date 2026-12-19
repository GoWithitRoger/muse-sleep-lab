export const LIVE_STALE_MS = 10000;

export function hasLiveSamples(samples: Record<string, number[]>): boolean {
  return Object.values(samples).some((values) => values.length > 0);
}

export function liveStateLabel(
  status: string | null,
  connected: boolean,
  lastSampleAt: number | null,
  now: number
): string {
  if (!status) return connected ? 'Standing by' : 'Offline';
  if (status === 'assembling') return 'Saving artifacts';
  if (status === 'stopping') return 'Stopping';
  if (!connected) return 'Reconnecting';
  if (lastSampleAt === null) return 'Waiting for EEG';
  return now - lastSampleAt > LIVE_STALE_MS ? 'EEG delayed' : 'Sampling';
}
