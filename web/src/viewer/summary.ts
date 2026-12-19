// Client side of muse_sleep_lab/results_summary.py (schema_version 2).

export const SUPPORTED_SCHEMA_VERSION = 2;

export type Stage = 'W' | 'N1' | 'N2' | 'N3' | 'REM' | '?' | '-';
export type StageView = 'clinical' | 'consumer';

export interface ResultsSummary {
  schema_version: number;
  summary_type: 'sleep_results_summary';
  generated_at: string;
  night: {
    id: string;
    started_at: string | null;
    stopped_at: string | null;
    part_count: number;
    synthetic: boolean;
  };
  scorer: {
    id: string;
    version: string | null;
    status: string | null;
    eeg_derivation: string | null;
    eog_derivation: string | null;
    reference: string | null;
  };
  metrics: {
    time_in_bed_min: number | null;
    recorded_min: number | null;
    not_recorded_min: number | null;
    unscored_min: number | null;
    total_sleep_min: number | null;
    sleep_share_of_staged_pct: number | null;
    sleep_onset_latency_min: number | null;
    waso_min: number | null;
    unknown_after_onset_min: number | null;
    stage_minutes: Record<'W' | 'N1' | 'N2' | 'N3' | 'REM', number | null>;
    stage_latency_min: Record<'N3' | 'REM', number | null>;
  };
  hypnogram: { epoch_s: number; stages: Stage[]; confidence: (number | null)[] };
  confidence: {
    mean: number | null;
    low_confidence_epochs: number;
    low_confidence_threshold: number;
    uncertain_gap_epochs: number;
  };
  signal_quality: {
    unscored_fraction: number;
    channels: { channel: string; artifact_fraction: number | null }[];
  };
  synthetic_reference: { scenario: string | null; stage_minutes: Partial<Record<Stage, number>> } | null;
  validation: { status: string; reason: string | null } | null;
  caveats: string[];
}

export interface StageRow {
  key: string;
  label: string;
  stages: Stage[];
  color: string;
}

// Rows top-to-bottom, the way Health and most hypnograms draw wake above sleep.
export const STAGE_ROWS: Record<StageView, StageRow[]> = {
  clinical: [
    { key: 'W', label: 'Wake', stages: ['W'], color: 'var(--stage-wake)' },
    { key: 'REM', label: 'REM', stages: ['REM'], color: 'var(--stage-rem)' },
    { key: 'N1', label: 'N1', stages: ['N1'], color: 'var(--stage-n1)' },
    { key: 'N2', label: 'N2', stages: ['N2'], color: 'var(--stage-core)' },
    { key: 'N3', label: 'N3', stages: ['N3'], color: 'var(--stage-deep)' }
  ],
  consumer: [
    { key: 'awake', label: 'Awake', stages: ['W'], color: 'var(--stage-wake)' },
    { key: 'rem', label: 'REM', stages: ['REM'], color: 'var(--stage-rem)' },
    { key: 'core', label: 'Core', stages: ['N1', 'N2'], color: 'var(--stage-core)' },
    { key: 'deep', label: 'Deep', stages: ['N3'], color: 'var(--stage-deep)' }
  ]
};

export function rowIndexFor(view: StageView, stage: Stage): number {
  return STAGE_ROWS[view].findIndex((row) => row.stages.includes(stage));
}

export function isStaged(stage: Stage): boolean {
  return stage !== '?' && stage !== '-';
}

/** Stage at an epoch index, or undefined past the end of the night. */
export function stageAt(summary: ResultsSummary, index: number): Stage | undefined {
  return summary.hypnogram.stages[index];
}

/** Minutes per displayed row, counted from staged epochs so it always matches the chart. */
export function rowMinutes(summary: ResultsSummary, view: StageView): { row: StageRow; minutes: number }[] {
  const epochMin = summary.hypnogram.epoch_s / 60;
  return STAGE_ROWS[view].map((row) => ({
    row,
    minutes: summary.hypnogram.stages.filter((stage) => isStaged(stage) && row.stages.includes(stage)).length * epochMin
  }));
}

const STAGE_VALUES: ReadonlySet<string> = new Set(['W', 'N1', 'N2', 'N3', 'REM', '?', '-']);
// 24 hours of 30-second slots, matching the exporter's bound.
const MAX_SLOTS = 2880;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * Structural check for one imported or stored night. Imported files are
 * untrusted, and a malformed night saved to IndexedDB would break every launch.
 */
export function isValidSummary(value: unknown): value is ResultsSummary {
  if (!isRecord(value) || value.schema_version !== SUPPORTED_SCHEMA_VERSION || value.summary_type !== 'sleep_results_summary') {
    return false;
  }
  const { night, hypnogram, metrics, scorer, confidence, signal_quality: quality, caveats, validation } = value;
  if (!isRecord(night) || typeof night.id !== 'string' || !night.id) return false;
  if (night.started_at !== null && (typeof night.started_at !== 'string' || !Number.isFinite(Date.parse(night.started_at)))) return false;
  if (!isRecord(hypnogram) || hypnogram.epoch_s !== 30) return false;
  const { stages, confidence: perSlot } = hypnogram;
  if (!Array.isArray(stages) || stages.length > MAX_SLOTS || !stages.every((stage) => typeof stage === 'string' && STAGE_VALUES.has(stage))) return false;
  if (!Array.isArray(perSlot) || perSlot.length !== stages.length) return false;
  if (!perSlot.every((item) => item === null || (typeof item === 'number' && Number.isFinite(item) && item >= 0 && item <= 1))) return false;
  if (!isRecord(metrics) || !isRecord(metrics.stage_minutes) || !isRecord(scorer) || !isRecord(confidence)) return false;
  if (!isRecord(quality) || !Array.isArray(quality.channels)) return false;
  if (validation !== null && (!isRecord(validation) || typeof validation.status !== 'string' || (validation.reason !== null && typeof validation.reason !== 'string'))) return false;
  return Array.isArray(caveats) && caveats.every((item) => typeof item === 'string');
}

/** Reject anything that isn't a summary or a snapshot we understand. */
export function parseImport(raw: unknown): ResultsSummary[] {
  if (!raw || typeof raw !== 'object') {
    throw new Error('File is not JSON results.');
  }
  const record = raw as Record<string, unknown>;
  const items =
    record.snapshot_type === 'sleep_results_snapshot'
      ? (record.summaries as unknown[])
      : record.summary_type === 'sleep_results_summary'
        ? [record]
        : null;
  if (!Array.isArray(items)) {
    throw new Error('File is not a Muse Sleep Lab results snapshot.');
  }
  return items.map((item) => {
    const summary = item as ResultsSummary;
    if (summary.schema_version === 1) {
      throw new Error('These results use the old v1 format; re-export from the Lab Center.');
    }
    if (summary.schema_version !== SUPPORTED_SCHEMA_VERSION) {
      throw new Error(`Unsupported results schema v${summary.schema_version}; update the viewer.`);
    }
    if (!isValidSummary(summary)) {
      throw new Error('This file contains a malformed night; re-export it from the Lab Center.');
    }
    return summary;
  });
}

export function formatDuration(minutes: number | null | undefined): string {
  if (minutes == null || !Number.isFinite(minutes)) {
    return '—';
  }
  const total = Math.round(minutes);
  const hours = Math.floor(total / 60);
  const mins = total % 60;
  return hours ? `${hours}h ${mins.toString().padStart(2, '0')}m` : `${mins}m`;
}

export function formatPercent(value: number | null | undefined, digits = 0): string {
  return value == null || !Number.isFinite(value) ? '—' : `${value.toFixed(digits)}%`;
}

export function formatClock(iso: string | null, offsetSeconds = 0): string {
  if (!iso) {
    return '—';
  }
  const date = new Date(new Date(iso).getTime() + offsetSeconds * 1000);
  return date.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
}

const SCORER_NAMES: Record<string, string> = {
  yasa_baseline: 'YASA',
  aisleep_spike: 'AISleep'
};

export function scorerName(id: string): string {
  return SCORER_NAMES[id] ?? id;
}

/** Short tag to tell nights apart; synthetic nights show their scenario. */
export function nightTag(summary: ResultsSummary): string | null {
  if (!summary.night.synthetic) {
    return null;
  }
  return summary.synthetic_reference?.scenario ?? 'synthetic';
}

export function nightLabel(summary: ResultsSummary): string {
  const iso = summary.night.started_at;
  if (!iso) {
    return summary.night.id;
  }
  return new Date(iso).toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
}

/** Overall trust level for the night. Drives the badge instead of a composite score. */
export function trustLevel(summary: ResultsSummary): 'ok' | 'review' | 'low' {
  const stages = summary.hypnogram.stages;
  const staged = stages.filter(isStaged).length || 1;
  const lowFraction = summary.confidence.low_confidence_epochs / staged;
  const unscored = summary.signal_quality.unscored_fraction;
  const bedMin = summary.metrics.time_in_bed_min || 0;
  const missingFraction = bedMin > 0 ? (summary.metrics.not_recorded_min ?? 0) / bedMin : 0;
  if (summary.validation?.status === 'user_disputed' || unscored > 0.3 || lowFraction > 0.4 || missingFraction > 0.25) {
    return 'low';
  }
  if (unscored > 0.1 || lowFraction > 0.2 || missingFraction > 0.1) {
    return 'review';
  }
  return 'ok';
}

const SYNODIC_DAYS = 29.530588853;
const REFERENCE_NEW_MOON_MS = Date.UTC(2000, 0, 6, 18, 14);
const MOON_NAMES = [
  'New Moon',
  'Waxing Crescent',
  'First Quarter',
  'Waxing Gibbous',
  'Full Moon',
  'Waning Gibbous',
  'Last Quarter',
  'Waning Crescent'
];

/** Astronomical moon phase (mean synodic approximation). fraction: 0 new, 0.5 full. */
export function moonPhase(iso: string): { name: string; fraction: number; illumination: number } | null {
  const time = Date.parse(iso);
  if (!Number.isFinite(time)) {
    return null;
  }
  const days = (time - REFERENCE_NEW_MOON_MS) / 86_400_000;
  const fraction = (((days / SYNODIC_DAYS) % 1) + 1) % 1;
  return {
    name: MOON_NAMES[Math.floor(fraction * 8 + 0.5) % 8],
    fraction,
    illumination: (1 - Math.cos(2 * Math.PI * fraction)) / 2
  };
}

/** SVG path (viewBox 0 0 20 20, r=9) for the lit part of the moon. */
export function moonLitPath(fraction: number): string {
  const k = Math.cos(2 * Math.PI * fraction);
  const rx = (Math.abs(k) * 9).toFixed(2);
  const waxing = fraction < 0.5;
  const sweep = waxing === k > 0 ? 0 : 1;
  const outer = waxing ? 1 : 0;
  return `M10 1A9 9 0 0 ${outer} 10 19A${rx} 9 0 0 ${sweep} 10 1Z`;
}

/** Longest run of consecutive N1/N2/N3/REM slots; W, ? and - all break it. */
export function longestSleepStretch(summary: ResultsSummary): { minutes: number; startOffsetS: number } | null {
  const { stages, epoch_s: epochS } = summary.hypnogram;
  let best = 0;
  let bestStart = 0;
  let run = 0;
  stages.forEach((stage, index) => {
    run = isStaged(stage) && stage !== 'W' ? run + 1 : 0;
    if (run > best) {
      best = run;
      bestStart = index - run + 1;
    }
  });
  return best ? { minutes: (best * epochS) / 60, startOffsetS: bestStart * epochS } : null;
}
