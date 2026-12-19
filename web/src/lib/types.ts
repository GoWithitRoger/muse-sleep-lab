export const CHANNELS = ['TP9', 'AF7', 'AF8', 'TP10'] as const;

export type MuseChannel = (typeof CHANNELS)[number];
export type ContactState = 'good' | 'ok' | 'poor' | 'unknown';

export interface StartSessionPayload {
  label?: string | null;
  board?: string | null;
  preset?: string | null;
  serial_number?: string | null;
  run_until_stopped?: boolean;
  safety_cap_s?: number | null;
  auto_analyze?: boolean;
}

export interface ContactQuality {
  state: ContactState;
  score: number | null;
  impedance: number | null;
  updatedAt: number | null;
}

export interface LiveFrame {
  batteryPercent: number | null;
  contactQuality: Partial<Record<MuseChannel, ContactQuality>>;
  sampleCount: number | null;
  sampleRate: number | null;
  samples: Record<MuseChannel, number[]>;
  sessionId: string | null;
  timestamp: string | null;
}

export interface SessionRecord {
  id: string;
  label: string | null;
  board: string | null;
  preset: string | null;
  status: string;
  error: string | null;
  startedAt: string | null;
  stoppedAt: string | null;
  durationSeconds: number | null;
  recordedDurationSeconds: number | null;
  wallClockDurationSeconds: number | null;
  coverageFraction: number | null;
  partCount: number;
  failedPartCount: number;
  partSessionIds: string[];
  partSummaries: SessionRecord[];
  restartEvents: RestartEvent[];
  restartEvent: RestartEvent | null;
  restartedAs: string | null;
  reportSessionId: string | null;
  logicalNightId: string | null;
  logicalPartSessionIds: string[];
  logicalPartCount: number;
  logicalReportSessionId: string | null;
  sampleCount: number | null;
  recordingProgress: RecordingProgress | null;
  reportUrl: string | null;
  repairAvailable: boolean;
  artifactRevision: number;
}

export interface ArtifactRecord {
  id: string;
  kind: string;
  filename: string;
  relativePath: string | null;
  metadata: Record<string, unknown>;
  registeredAt: string | null;
  modifiedAt: string | null;
  sizeBytes: number | null;
  mimeType: string | null;
  available: boolean;
  downloadUrl: string | null;
}

export interface SessionDetail extends SessionRecord {
  artifacts: ArtifactRecord[];
}

export interface RecordingProgress {
  phase: string | null;
  streamStarted: boolean | null;
  connected: boolean | null;
  hasDefaultSegments: boolean;
  hasEegSamples: boolean;
  latestSampleCount: number | null;
  sampleCount: number | null;
  defaultSegmentCount: number | null;
  segmentSampleCount: number | null;
  lastSegmentSampleCount: number | null;
  lastSegmentIndex: number | null;
  firstSampleTime: number | null;
  lastSampleTime: number | null;
  firstSampleElapsedSeconds: number | null;
  lastSampleElapsedSeconds: number | null;
  evidenceSource: string | null;
  reconnectState?: string | null;
  reconnectAttempt?: number | null;
  reconnectNextAttemptAt?: string | null;
  reconnectReason?: string | null;
  retryArmed?: boolean | null;
}

export interface NightAnalysisResult {
  jobId: string | null;
  nightId: string | null;
  status: string | null;
}

export interface RestartEvent {
  sessionId: string;
  restartedAs: string;
  reason: string | null;
  at: string | null;
  timing: Record<string, unknown> | null;
  captureChainFile: string | null;
  childReturncode: number | null;
}

export interface JobRecord {
  id: string;
  sessionId: string | null;
  kind: string;
  lane: string;
  title: string;
  status: string;
  progress: number | null;
  message: string | null;
  error: string | null;
  createdAt: string | null;
  startedAt: string | null;
  finishedAt: string | null;
  updatedAt: string | null;
  result: Record<string, unknown> | null;
  restartedAs: string | null;
  restartTiming: Record<string, unknown> | null;
  captureChainFile: string | null;
  childReturncode: number | null;
  recordingRestart: RestartEvent | null;
  sampleCount: number | null;
  recordingProgress: RecordingProgress | null;
  stageValidation: Record<string, unknown> | null;
}

export interface PreflightBoard {
  board: string;
  label: string;
  boardId: number | null;
  defaultPreset: string | null;
  available: boolean;
  staticUsable: boolean;
  supportCategory: string;
  connectionKind: string;
  samplingRateHz: number | null;
  eegChannelCount: number;
  channelMap: Record<string, unknown>;
  eegChannelNames: string[];
  note: string | null;
}

export interface PreflightStatus {
  brainflowVersion: string | null;
  pythonVersion: string | null;
  system: string | null;
  macos: string | null;
  defaultBoard: string | null;
  defaultPreset: string | null;
  bluetoothStatus: string | null;
  bluetoothReady: boolean | null;
  launcherContext: string | null;
  bluetoothNote: string | null;
  recordingsRoot: string | null;
  boards: PreflightBoard[];
}

type UnknownRecord = Record<string, unknown>;

export function emptySamples(): Record<MuseChannel, number[]> {
  return {
    TP9: [],
    AF7: [],
    AF8: [],
    TP10: []
  };
}

export function unknownContactQuality(): ContactQuality {
  return {
    state: 'unknown',
    score: null,
    impedance: null,
    updatedAt: null
  };
}

export function getReportUrl(session: SessionRecord | null) {
  if (!session) {
    return '';
  }

  return session.reportUrl ?? '';
}

export function normalizeLiveFrame(input: unknown): LiveFrame | null {
  const raw = typeof input === 'string' ? safeJson(input) : input;

  if (!isRecord(raw)) {
    return null;
  }

  if (raw.type !== undefined && raw.type !== 'live') {
    return null;
  }

  const samples = emptySamples();
  // The recorder supplies eeg and samples as aliases of the same snapshot.
  const source = raw.eeg ?? raw.samples ?? raw.channels;
  collectSampleObject(samples, source);
  collectSampleRows(samples, source, raw.channel_order ?? raw.channelOrder);

  const contactSource =
    raw.contact_quality ?? raw.contactQuality ?? raw.contacts ?? raw.contact ?? null;

  return {
    batteryPercent: pickNumber(raw, ['battery_percent', 'batteryPercent', 'battery', 'battery_level']),
    contactQuality: normalizeContactQuality(contactSource),
    sampleCount: pickNumber(raw, ['sample_count', 'sampleCount', 'samples_total', 'totalSamples']),
    sampleRate: pickNumber(raw, ['sample_rate', 'sampleRate', 'hz']),
    samples,
    sessionId: pickString(raw, ['session_id', 'sessionId']),
    timestamp: pickString(raw, ['timestamp', 'time', 'created_at', 'at'])
  };
}

function safeJson(input: string): unknown {
  try {
    return JSON.parse(input);
  } catch {
    return null;
  }
}

function isRecord(value: unknown): value is UnknownRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function channelFromKey(key: string): MuseChannel | null {
  const normalized = key.toUpperCase();
  return CHANNELS.find((channel) => channel === normalized) ?? null;
}

function pickNumber(source: UnknownRecord, keys: string[]) {
  for (const key of keys) {
    const value = toNumber(source[key]);
    if (value !== null) {
      return value;
    }
  }

  return null;
}

function pickString(source: UnknownRecord, keys: string[]) {
  for (const key of keys) {
    const value = source[key];
    if (typeof value === 'string' && value.trim()) {
      return value;
    }
  }

  return null;
}

function toNumber(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }

  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }

  return null;
}

function collectSampleObject(target: Record<MuseChannel, number[]>, value: unknown) {
  if (!isRecord(value)) {
    return;
  }

  for (const [key, channelValue] of Object.entries(value)) {
    const channel = channelFromKey(key);
    if (!channel) {
      continue;
    }

    if (Array.isArray(channelValue)) {
      target[channel].push(...channelValue.map(toNumber).filter(isNumber));
      continue;
    }

    if (isRecord(channelValue) && Array.isArray(channelValue.samples)) {
      target[channel].push(...channelValue.samples.map(toNumber).filter(isNumber));
      continue;
    }

    const singleValue = toNumber(channelValue);
    if (singleValue !== null) {
      target[channel].push(singleValue);
    }
  }
}

function collectSampleRows(
  target: Record<MuseChannel, number[]>,
  rows: unknown,
  channelOrder: unknown
) {
  if (!Array.isArray(rows)) {
    return;
  }

  const order = Array.isArray(channelOrder)
    ? channelOrder.map((item) => (typeof item === 'string' ? channelFromKey(item) : null))
    : [];

  for (const row of rows) {
    if (isRecord(row)) {
      collectSampleObject(target, row);
      continue;
    }

    if (Array.isArray(row) && order.length) {
      row.forEach((value, index) => {
        const channel = order[index];
        const sample = toNumber(value);
        if (channel && sample !== null) {
          target[channel].push(sample);
        }
      });
    }
  }
}

function normalizeContactQuality(value: unknown): Partial<Record<MuseChannel, ContactQuality>> {
  if (!isRecord(value)) {
    return {};
  }

  const quality: Partial<Record<MuseChannel, ContactQuality>> = {};

  for (const [key, channelValue] of Object.entries(value)) {
    const channel = channelFromKey(key);
    if (channel) {
      quality[channel] = normalizeContactValue(channelValue);
    }
  }

  return quality;
}

function normalizeContactValue(value: unknown): ContactQuality {
  const quality = unknownContactQuality();
  quality.updatedAt = Date.now();

  if (typeof value === 'string') {
    quality.state = normalizeContactState(value);
    return quality;
  }

  const numericValue = toNumber(value);
  if (numericValue !== null) {
    quality.score = numericValue;
    quality.state = stateFromScore(numericValue);
    return quality;
  }

  if (!isRecord(value)) {
    return quality;
  }

  const state = pickString(value, ['state', 'status', 'quality']);
  quality.state = state ? normalizeContactState(state) : quality.state;
  quality.score = pickNumber(value, ['score', 'value', 'quality_score']);
  quality.impedance = pickNumber(value, ['impedance', 'impedance_kohm', 'impedanceKohm']);

  if (quality.state === 'unknown' && quality.score !== null) {
    quality.state = stateFromScore(quality.score);
  }

  return quality;
}

function normalizeContactState(value: string): ContactState {
  const normalized = value.toLowerCase();

  if (['good', 'connected', 'clean', 'excellent'].includes(normalized)) {
    return 'good';
  }

  if (['ok', 'fair', 'warning', 'medium'].includes(normalized)) {
    return 'ok';
  }

  if (['poor', 'bad', 'disconnected', 'noisy', 'low'].includes(normalized)) {
    return 'poor';
  }

  return 'unknown';
}

function stateFromScore(score: number): ContactState {
  if (score > 1) {
    if (score >= 75) {
      return 'good';
    }

    if (score >= 40) {
      return 'ok';
    }

    return 'poor';
  }

  if (score >= 0.75) {
    return 'good';
  }

  if (score >= 0.4) {
    return 'ok';
  }

  return 'poor';
}

function isNumber(value: number | null): value is number {
  return value !== null;
}
