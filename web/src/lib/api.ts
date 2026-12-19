import type {
  JobRecord,
  ArtifactRecord,
  PreflightBoard,
  PreflightStatus,
  RecordingProgress,
  RestartEvent,
  SessionRecord,
  SessionDetail,
  StartSessionPayload,
  NightAnalysisResult
} from './types';

type UnknownRecord = Record<string, unknown>;

const API_BASE = (import.meta.env.VITE_API_BASE ?? '').replace(/\/$/, '');

export async function fetchSessions(): Promise<SessionRecord[]> {
  const catalog = await fetchSessionCatalog();
  return catalog.sessions;
}

export async function fetchSessionCatalog(): Promise<{ sessions: SessionRecord[]; nights: SessionRecord[] }> {
  const data = await requestJson<unknown>('/api/sessions');
  return {
    sessions: normalizeSessions(data),
    nights: normalizeNights(data)
  };
}

export async function fetchSessionDetail(sessionId: string): Promise<SessionDetail | null> {
  const data = await requestJson<unknown>(`/api/sessions/${encodeURIComponent(sessionId)}`);
  const raw = isRecord(data) && isRecord(data.session) ? data.session : data;
  const session = normalizeSession(raw);
  if (!session) {
    return null;
  }
  const artifacts = arrayFrom(raw, ['artifacts', 'files']).map(normalizeArtifactRecord).filter(isArtifactRecord);
  return { ...session, artifacts };
}

export async function fetchJobs(): Promise<JobRecord[]> {
  const data = await requestJson<unknown>('/api/jobs');
  return normalizeJobs(data);
}

export async function fetchPreflight(): Promise<PreflightStatus> {
  const data = await requestJson<unknown>('/api/preflight');
  return normalizePreflight(data);
}

export async function startSession(payload: StartSessionPayload) {
  const data = await requestJson<unknown>('/api/sessions/start', {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  return normalizeSession(data);
}

export async function stopSession(sessionId: string) {
  const data = await requestJson<unknown>(`/api/sessions/${encodeURIComponent(sessionId)}/stop`, {
    method: 'POST'
  });

  return normalizeSession(data);
}

export async function assembleSession(
  sessionId: string,
  reason = 'Archive requested post-capture artifact recovery.'
) {
  const data = await requestJson<unknown>(`/api/sessions/${encodeURIComponent(sessionId)}/assemble`, {
    method: 'POST',
    body: JSON.stringify({ reason })
  });

  return normalizeJob(data);
}

export async function analyzeNight(nightId: string, payload: { eeg: string }) {
  const data = await requestJson<unknown>(`/api/nights/${encodeURIComponent(nightId)}/analyze`, {
    method: 'POST',
    body: JSON.stringify(payload)
  });
  const raw = isRecord(data) ? data : {};
  return {
    jobId: pickString(raw, ['job_id', 'jobId']),
    nightId: pickString(raw, ['night_id', 'nightId']),
    status: pickString(raw, ['status'])
  } satisfies NightAnalysisResult;
}

export async function mergeNights(nightId: string, nightIds: readonly string[]) {
  const data = await requestJson<unknown>(`/api/nights/${encodeURIComponent(nightId)}/merge`, {
    method: 'POST',
    body: JSON.stringify({ night_ids: nightIds })
  });
  const raw = isRecord(data) && isRecord(data.night) ? data.night : data;
  return normalizeSession(raw);
}

export function liveSocketUrl() {
  const explicitBase = import.meta.env.VITE_WS_BASE;
  const apiBase = import.meta.env.VITE_API_BASE;
  const base = explicitBase || apiBase || window.location.origin;
  const url = new URL('/ws/live', base);

  if (url.protocol === 'http:') {
    url.protocol = 'ws:';
  }

  if (url.protocol === 'https:') {
    url.protocol = 'wss:';
  }

  return url.toString();
}

let tokenBootstrap: Promise<void> | null = null;

export function ensureLocalToken(): Promise<void> {
  if (!tokenBootstrap) tokenBootstrap = bootstrapLocalToken().finally(() => { tokenBootstrap = null; });
  return tokenBootstrap;
}

async function bootstrapLocalToken() {
  const response = await fetch(`${API_BASE}/__muse_sleep_lab_bootstrap__`, {
    credentials: 'include',
    cache: 'no-store',
    signal: AbortSignal.timeout(15000),
    headers: { Accept: 'text/html' }
  });
  if (!response.ok) {
    const message = await response.text();
    throw new Error(formatHttpError(response, message));
  }
}

async function requestJson<T>(path: string, init: RequestInit = {}, retryAfterTokenBootstrap = true): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    ...init,
    signal: init.signal ?? (!init.method || init.method === 'GET' ? AbortSignal.timeout(15000) : undefined),
    credentials: 'include',
    headers: {
      Accept: 'application/json',
      ...(init.body ? { 'Content-Type': 'application/json' } : {}),
      ...init.headers
    }
  });

  if (response.status === 401 && retryAfterTokenBootstrap) {
    await ensureLocalToken();
    return requestJson<T>(path, init, false);
  }

  if (!response.ok) {
    const message = await response.text();
    throw new Error(formatHttpError(response, message));
  }

  if (response.status === 204) {
    return null as T;
  }

  return (await response.json()) as T;
}

function formatHttpError(response: Response, body: string) {
  const detail = parseErrorDetail(body);
  const status = `${response.status} ${response.statusText}`.trim();
  return detail ? `${status}: ${detail}` : status;
}

function parseErrorDetail(body: string) {
  if (!body.trim()) {
    return '';
  }

  try {
    const parsed = JSON.parse(body) as unknown;
    if (isRecord(parsed)) {
      const detail = parsed.detail ?? parsed.message ?? parsed.error;
      if (typeof detail === 'string') {
        return detail;
      }
    }
  } catch {
    return body;
  }

  return body;
}

function normalizeSessions(value: unknown): SessionRecord[] {
  const items = arrayFrom(value, ['sessions', 'items', 'results']);
  return items.map(normalizeSession).filter(isSessionRecord);
}

function normalizeNights(value: unknown): SessionRecord[] {
  const items = arrayFrom(value, ['nights']);
  return items.map(normalizeSession).filter(isSessionRecord);
}

function normalizeJobs(value: unknown): JobRecord[] {
  const items = arrayFrom(value, ['jobs', 'items', 'results']);
  return items.map(normalizeJob).filter(isJobRecord);
}

function normalizePreflight(value: unknown): PreflightStatus {
  const raw = isRecord(value) && isRecord(value.preflight) ? value.preflight : value;
  const preflight = isRecord(raw) ? raw : {};
  const brainflow = isRecord(preflight.brainflow) ? preflight.brainflow : {};
  const platform = isRecord(preflight.platform) ? preflight.platform : {};
  const defaults = isRecord(preflight.defaults) ? preflight.defaults : {};
  const bluetooth = isRecord(preflight.bluetooth) ? preflight.bluetooth : {};
  const data = isRecord(preflight.data) ? preflight.data : {};
  const boards = Array.isArray(preflight.boards) ? preflight.boards : [];

  return {
    brainflowVersion: pickString(brainflow, ['version']),
    pythonVersion: pickString(platform, ['python']),
    system: pickString(platform, ['system']),
    macos: pickString(platform, ['macos']),
    defaultBoard: pickString(defaults, ['board']),
    defaultPreset: pickString(defaults, ['preset']),
    bluetoothStatus: pickString(bluetooth, ['status']),
    bluetoothReady: pickBoolean(bluetooth, ['ready']),
    launcherContext: pickString(bluetooth, ['launcher_context', 'launcherContext']),
    bluetoothNote: pickString(bluetooth, ['note']),
    recordingsRoot: pickString(data, ['recordings_root', 'recordingsRoot']),
    boards: boards.map(normalizePreflightBoard).filter(isPreflightBoard)
  };
}

function normalizePreflightBoard(value: unknown): PreflightBoard | null {
  if (!isRecord(value)) {
    return null;
  }

  const board = pickString(value, ['board']);
  if (!board) {
    return null;
  }

  const names = Array.isArray(value.eeg_channel_names)
    ? value.eeg_channel_names.filter((item): item is string => typeof item === 'string')
    : [];

  return {
    board,
    label: pickString(value, ['label']) ?? board,
    boardId: pickNumber(value, ['board_id', 'boardId']),
    defaultPreset: pickString(value, ['default_preset', 'defaultPreset']),
    available: value.available === true,
    staticUsable: value.static_usable === true || value.staticUsable === true,
    supportCategory: pickString(value, ['support_category', 'supportCategory']) ?? 'unknown',
    connectionKind: pickString(value, ['connection_kind', 'connectionKind']) ?? 'unknown',
    samplingRateHz: pickNumber(value, ['sampling_rate_hz', 'samplingRateHz']),
    eegChannelCount: pickNumber(value, ['eeg_channel_count', 'eegChannelCount']) ?? names.length,
    channelMap: isRecord(value.channel_map) ? value.channel_map : isRecord(value.channelMap) ? value.channelMap : {},
    eegChannelNames: names,
    note: pickString(value, ['note'])
  };
}

function arrayFrom(value: unknown, keys: string[]): unknown[] {
  if (Array.isArray(value)) {
    return value;
  }

  if (!isRecord(value)) {
    return [];
  }

  for (const key of keys) {
    if (Array.isArray(value[key])) {
      return value[key] as unknown[];
    }
  }

  return [];
}

function normalizeSession(value: unknown): SessionRecord | null {
  if (!isRecord(value)) {
    return null;
  }

  const id = pickString(value, ['id', 'session_id', 'sessionId', 'path', 'name']);
  if (!id) {
    return null;
  }

  return {
    id,
    label: pickString(value, ['label', 'name', 'title']),
    board: pickString(value, ['board', 'board_name', 'boardName']),
    preset: pickString(value, ['preset']),
    status: pickString(value, ['status', 'state']) ?? 'unknown',
    error: pickString(value, ['error']),
    startedAt: pickString(value, ['started_at', 'startedAt', 'created_at', 'createdAt']),
    stoppedAt: pickString(value, ['stopped_at', 'stoppedAt', 'ended_at', 'endedAt']),
    durationSeconds: pickNumber(value, ['duration_seconds', 'durationSeconds', 'elapsed_seconds']),
    recordedDurationSeconds: pickNumber(value, [
      'recorded_duration_s',
      'recordedDurationSeconds',
      'actual_duration_s',
      'actualDurationSeconds'
    ]),
    wallClockDurationSeconds: pickNumber(value, ['wall_clock_duration_s', 'wallClockDurationSeconds']),
    coverageFraction: pickNumber(value, ['coverage_fraction', 'coverageFraction']),
    partCount: pickNumber(value, ['part_count', 'partCount']) ?? 1,
    failedPartCount: pickNumber(value, ['failed_part_count', 'failedPartCount']) ?? 0,
    partSessionIds: pickStringArray(value, ['part_session_ids', 'partSessionIds']),
    partSummaries: normalizeSessionArray(value, ['part_summaries', 'partSummaries']),
    restartEvents: normalizeRestartEvents(value, ['restart_events', 'restartEvents']),
    restartEvent: normalizeRestartEvent(value.restart_event ?? value.restartEvent),
    restartedAs: pickString(value, ['restarted_as', 'restartedAs']),
    reportSessionId: pickString(value, ['report_session_id', 'reportSessionId']),
    logicalNightId: pickString(value, ['logical_night_id', 'logicalNightId']),
    logicalPartSessionIds: pickStringArray(value, ['logical_part_session_ids', 'logicalPartSessionIds']),
    logicalPartCount: pickNumber(value, ['logical_part_count', 'logicalPartCount']) ?? 1,
    logicalReportSessionId: pickString(value, ['logical_report_session_id', 'logicalReportSessionId']),
    sampleCount: pickNumber(value, ['sample_count', 'sampleCount', 'samples_total', 'totalSamples']),
    recordingProgress: normalizeRecordingProgress(value.recording_progress ?? value.recordingProgress),
    reportUrl: pickString(value, ['report_url', 'reportUrl', 'report_href', 'reportHref']),
    repairAvailable: pickBoolean(value, ['repair_available', 'repairAvailable']) ?? false,
    artifactRevision: pickNumber(value, ['artifact_revision', 'artifactRevision']) ?? 0
  };
}

export function normalizeArtifactRecord(value: unknown): ArtifactRecord | null {
  if (!isRecord(value)) {
    return null;
  }
  const id = pickString(value, ['id', 'artifact_id', 'artifactId']);
  if (!id) {
    return null;
  }
  const kind = pickString(value, ['kind', 'type', 'artifact_kind', 'artifactKind']) ?? 'unknown';
  const filename = pickString(value, ['filename', 'file_name', 'fileName', 'name']) ?? 'Unknown file';
  const downloadUrl = safeArtifactDownloadUrl(pickString(value, ['download_url', 'downloadUrl', 'url']));
  return {
    id,
    kind,
    filename,
    relativePath: pickString(value, ['relative_path', 'relativePath', 'path']),
    metadata: pickRecord(value, ['metadata', 'meta']) ?? {},
    registeredAt: pickString(value, ['registered_at', 'registeredAt', 'created_at', 'createdAt']),
    modifiedAt: pickString(value, ['modified_at', 'modifiedAt', 'updated_at', 'updatedAt']),
    sizeBytes: pickNumber(value, ['size_bytes', 'sizeBytes', 'size']),
    mimeType: pickString(value, ['mime_type', 'mimeType', 'content_type', 'contentType']),
    available: downloadUrl !== null && (value.available === true || value.available === undefined),
    downloadUrl
  };
}

function safeArtifactDownloadUrl(value: string | null): string | null {
  if (!value || !/^\/api\/sessions\/[^/?#]+\/artifacts\/\d+\/download$/.test(value)) {
    return null;
  }
  return value;
}

function normalizeSessionArray(source: UnknownRecord, keys: string[]) {
  return arrayFrom(source, keys).map(normalizeSession).filter(isSessionRecord);
}

function normalizeJob(value: unknown): JobRecord | null {
  const raw = isRecord(value) && isRecord(value.job) ? value.job : value;
  if (!isRecord(raw)) {
    return null;
  }

  const id = pickString(raw, ['id', 'job_id', 'jobId']);
  if (!id) {
    return null;
  }

  const error = pickString(raw, ['error']);
  const result = pickRecord(raw, ['result', 'result_json', 'resultJson']);
  const restartedAs = pickString(raw, ['restarted_as', 'restartedAs']);

  return {
    id,
    sessionId: pickString(raw, ['session_id', 'sessionId']),
    kind: pickString(raw, ['kind', 'type', 'task']) ?? 'job',
    lane: pickString(raw, ['lane']) ?? 'operations',
    title: pickString(raw, ['title', 'name']) ?? id,
    status: pickString(raw, ['status', 'state']) ?? 'queued',
    progress: clampProgress(pickNumber(raw, ['progress', 'percent', 'progress_percent'])),
    message: pickString(raw, ['message', 'detail', 'status_text', 'statusText']) ?? error,
    error,
    createdAt: pickString(raw, ['created_at', 'createdAt', 'queued_at', 'queuedAt']),
    startedAt: pickString(raw, ['started_at', 'startedAt']),
    finishedAt: pickString(raw, ['finished_at', 'finishedAt']),
    updatedAt: pickString(raw, ['updated_at', 'updatedAt', 'finished_at', 'finishedAt']),
    result,
    restartedAs,
    restartTiming: pickRecord(raw, ['restart_timing', 'restartTiming']),
    captureChainFile: pickString(raw, ['capture_chain_file', 'captureChainFile']),
    childReturncode: pickNumber(raw, ['child_returncode', 'childReturncode', 'child_return_code', 'childReturnCode']),
    recordingRestart: normalizeRestartEvent(raw.recording_restart ?? raw.recordingRestart),
    sampleCount: pickNumber(raw, ['sample_count', 'sampleCount']),
    recordingProgress: normalizeRecordingProgress(raw.recording_progress ?? raw.recordingProgress),
    stageValidation: pickRecord(raw, ['stage_validation', 'stageValidation'])
  };
}

function normalizeRecordingProgress(value: unknown): RecordingProgress | null {
  if (!isRecord(value)) {
    return null;
  }
  return {
    phase: pickString(value, ['phase']),
    streamStarted: pickBoolean(value, ['stream_started', 'streamStarted']),
    connected: pickBoolean(value, ['connected']),
    hasDefaultSegments: pickBoolean(value, ['has_default_segments', 'hasDefaultSegments']) ?? false,
    hasEegSamples: pickBoolean(value, ['has_eeg_samples', 'hasEegSamples']) ?? false,
    latestSampleCount: pickNumber(value, ['latest_sample_count', 'latestSampleCount']),
    sampleCount: pickNumber(value, ['sample_count', 'sampleCount']),
    defaultSegmentCount: pickNumber(value, ['default_segment_count', 'defaultSegmentCount']),
    segmentSampleCount: pickNumber(value, ['segment_sample_count', 'segmentSampleCount']),
    lastSegmentSampleCount: pickNumber(value, ['last_segment_sample_count', 'lastSegmentSampleCount']),
    lastSegmentIndex: pickNumber(value, ['last_segment_index', 'lastSegmentIndex']),
    firstSampleTime: pickNumber(value, ['first_sample_time', 'firstSampleTime']),
    lastSampleTime: pickNumber(value, ['last_sample_time', 'lastSampleTime']),
    firstSampleElapsedSeconds: pickNumber(value, ['first_sample_elapsed_s', 'firstSampleElapsedSeconds']),
    lastSampleElapsedSeconds: pickNumber(value, ['last_sample_elapsed_s', 'lastSampleElapsedSeconds']),
    evidenceSource: pickString(value, ['evidence_source', 'evidenceSource']),
    reconnectState: pickString(value, ['reconnect_state', 'reconnectState', 'runtime_status', 'runtimeStatus']),
    reconnectAttempt: pickNumber(value, ['reconnect_attempt', 'reconnectAttempt']),
    reconnectNextAttemptAt: pickString(value, ['reconnect_next_attempt_at', 'reconnectNextAttemptAt']),
    reconnectReason: pickString(value, ['reconnect_reason', 'reconnectReason']),
    retryArmed: pickBoolean(value, ['retry_armed', 'retryArmed'])
  };
}

function normalizeRestartEvents(source: UnknownRecord, keys: string[]) {
  return arrayFrom(source, keys).map(normalizeRestartEvent).filter(isRestartEvent);
}

function normalizeRestartEvent(value: unknown): RestartEvent | null {
  if (!isRecord(value)) {
    return null;
  }

  const sessionId = pickString(value, ['session_id', 'sessionId']);
  const restartedAs = pickString(value, ['restarted_as', 'restartedAs']);
  if (!sessionId || !restartedAs) {
    return null;
  }

  return {
    sessionId,
    restartedAs,
    reason: pickString(value, ['reason', 'error']),
    at: pickString(value, ['at', 'updated_at', 'updatedAt', 'finished_at', 'finishedAt']),
    timing: pickRecord(value, ['timing']),
    captureChainFile: pickString(value, ['capture_chain_file', 'captureChainFile']),
    childReturncode: pickNumber(value, ['child_returncode', 'childReturncode', 'child_return_code', 'childReturnCode'])
  };
}

function isRecord(value: unknown): value is UnknownRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isSessionRecord(value: SessionRecord | null): value is SessionRecord {
  return value !== null;
}

function isArtifactRecord(value: ArtifactRecord | null): value is ArtifactRecord {
  return value !== null;
}

function isJobRecord(value: JobRecord | null): value is JobRecord {
  return value !== null;
}

function isRestartEvent(value: RestartEvent | null): value is RestartEvent {
  return value !== null;
}

function isPreflightBoard(value: PreflightBoard | null): value is PreflightBoard {
  return value !== null;
}

function pickString(source: UnknownRecord, keys: string[]) {
  for (const key of keys) {
    const value = source[key];
    if (typeof value === 'string' && value.trim() !== '') {
      return value;
    }

    if (typeof value === 'number' && Number.isFinite(value)) {
      return String(value);
    }
  }

  return null;
}

function pickRecord(source: UnknownRecord, keys: string[]): Record<string, unknown> | null {
  for (const key of keys) {
    const value = source[key];
    if (isRecord(value)) {
      return value;
    }
  }

  return null;
}

function pickNumber(source: UnknownRecord, keys: string[]) {
  for (const key of keys) {
    const value = source[key];

    if (typeof value === 'number' && Number.isFinite(value)) {
      return value;
    }

    if (typeof value === 'string' && value.trim() !== '') {
      const parsed = Number(value);
      if (Number.isFinite(parsed)) {
        return parsed;
      }
    }
  }

  return null;
}

function pickStringArray(source: UnknownRecord, keys: string[]) {
  for (const key of keys) {
    const value = source[key];
    if (Array.isArray(value)) {
      return value.filter((item): item is string => typeof item === 'string' && item.trim() !== '');
    }
  }

  return [];
}

function pickBoolean(source: UnknownRecord, keys: string[]) {
  for (const key of keys) {
    const value = source[key];
    if (typeof value === 'boolean') {
      return value;
    }
  }

  return null;
}

function clampProgress(value: number | null) {
  if (value === null) {
    return null;
  }

  const normalized = value > 0 && value <= 1 ? value * 100 : value;
  return Math.max(0, Math.min(100, normalized));
}

export async function fetchEpochReview(nightId: string, epoch: number, channel: string) {
  return requestJson<{ review: import('./review-types').EpochReview; annotations: import('./review-types').ReviewNotes }>(
    `/api/nights/${encodeURIComponent(nightId)}/epoch-review?epoch=${epoch}&channel=${encodeURIComponent(channel)}`
  );
}

export async function saveReviewNote(nightId: string, epoch: number, revision: number, text: string) {
  return requestJson<{annotations: import('./review-types').ReviewNotes}>(
    `/api/nights/${encodeURIComponent(nightId)}/review-notes`,
    {method: 'POST', body: JSON.stringify({epoch_index: epoch, revision, text})}
  );
}
