<script lang="ts">
  import {
    Activity,
    Archive,
    BatteryMedium,
    BrainCircuit,
    CircleStop,
    Clock3,
    Database,
    Download,
    FlaskConical,
    Gauge,
    ListChecks,
    MoonStar,
    Play,
    Radio,
    RefreshCw,
    ShieldCheck,
    Wifi,
    WifiOff
  } from '@lucide/svelte';
  import { onMount } from 'svelte';
  import EegCanvas from './lib/EegCanvas.svelte';
  import ArchiveNavigator from './lib/ArchiveNavigator.svelte';
  import QuietCapture from './lib/QuietCapture.svelte';
  import NightComparison from './lib/NightComparison.svelte';
  import EpochReview from './lib/EpochReview.svelte';
  import { LIVE_STALE_MS, hasLiveSamples, liveStateLabel as describeLiveState } from './lib/live-state';
  import EmptyState from './lib/EmptyState.svelte';
  import ProgressBar from './lib/ProgressBar.svelte';
  import StatusBadge from './lib/StatusBadge.svelte';
  import {
    assembleSession,
    analyzeNight,
    ensureLocalToken,
    fetchJobs,
    fetchPreflight,
    fetchSessionCatalog,
    fetchSessionDetail,
    liveSocketUrl,
    startSession,
    stopSession,
    mergeNights
  } from './lib/api';
  import { cn } from './lib/cn';
  import {
    CHANNELS,
    emptySamples,
    getReportUrl,
    normalizeLiveFrame,
    unknownContactQuality,
    type ContactQuality,
    type JobRecord,
    type MuseChannel,
    type PreflightBoard,
    type PreflightStatus,
    type RecordingProgress,
    type RestartEvent,
    type SessionRecord,
    type SessionDetail
  } from './lib/types';

  type LiveStatus = 'connecting' | 'open' | 'closed' | 'error';
  type BusyAction = 'start' | 'stop' | 'analyze' | 'merge' | 'repair' | 'refresh' | '';
  type RecordingBoard = 'muse-s-athena' | 'muse-s' | 'muse-s-bled' | 'synthetic-headband' | 'synthetic';
  type AppView = 'lab' | 'sessions';
  type BrowserTab = 'sessions' | 'runs';
  type RecordingStatusNotice = {
    sessionId: string;
    status: string | null;
    error: string | null;
    message: string | null;
    at: string | null;
    restartedAs: string | null;
    timing: Record<string, unknown> | null;
  };

  const recordingBoardOptions: Array<{ value: RecordingBoard; label: string }> = [
    { value: 'muse-s-athena', label: 'Muse S Athena' },
    { value: 'muse-s', label: 'Muse S' },
    { value: 'muse-s-bled', label: 'Muse S BLED (dongle)' },
    { value: 'synthetic-headband', label: 'Synthetic headband' },
    { value: 'synthetic', label: 'Synthetic' }
  ];
  const defaultRecordingMinutes = 30;
  const minRecordingMinutes = 0.05;
  const maxRecordingMinutes = 720;
  const appViewOptions: AppView[] = ['lab', 'sessions'];
  const browserTabOptions: BrowserTab[] = ['sessions', 'runs'];

  let sessions: SessionRecord[] = [];
  let nights: SessionRecord[] = [];
  let jobs: JobRecord[] = [];
  let preflight: PreflightStatus | null = null;
  let appView: AppView = 'lab';
  let quietMode = false;
  let reviewDrafts: Record<string, string> = {};
  let selectedSessionId = '';
  let selectedReportNightId = '';
  let selectedMergeNightId = '';
  let browserTab: BrowserTab = 'sessions';
  let activeSessionId = '';
  let sessionLabel = '';
  let recordingBoard: RecordingBoard = 'muse-s';
  let preset = 'p61';
  let serialNumber = '';
  let recordingHasTimeLimit = false;
  let recordingMinutes = defaultRecordingMinutes;
  let liveStatus: LiveStatus = 'closed';
  let busyAction: BusyAction = '';
  let recorderError = '';
  let analysisError = '';
  let initialLoading = true;
  let bootstrapError = '';
  let catalogError = '';
  let jobsError = '';
  let sessionsRefreshing = false;
  let jobsRefreshing = false;
  let preflightRefreshing = false;
  let preflightError = '';
  let lastFrameAt: number | null = null;
  let liveSessionId = '';
  let disposed = false;
  let batteryPercent: number | null = null;
  let sampleRate: number | null = null;
  let sampleCount = 0;
  let recorderStatusBySession: Record<string, RecordingStatusNotice> = {};
  let lastRecorderStatus: RecordingStatusNotice | null = null;
  let nowMs = Date.now();
  let samples = emptySamples();
  let contactQuality = createUnknownContacts();
  let socket: WebSocket | null = null;
  const REPORT_FRAME_MIN_HEIGHT = 900;
  let reportRequestKey = '';
  let lastReportRequestKey = '';
  let reportRetryCount = 0;
  let reportLoadState: 'loading' | 'ready' | 'error' = 'loading';
  let reportLoadError = '';
  let urlStateReady = false;
  let lastSyncedUrl = '';
  let sessionTimer: number | undefined;
  let progressTimer: number | undefined;
  let reconnectTimer: number | undefined;
  let statusRefreshTimer: number | undefined;
  let selectedPartDetail: SessionDetail | null = null;
  let selectedPartDetailCache: Record<string, SessionDetail> = {};
  let selectedPartDetailLoadingId = '';
  let selectedPartDetailError = '';
  let selectedPartDetailRequest = 0;
  let repairError = '';
  let recoveryErrorPartId = '';

  $: orderedSessions = sessions.toSorted((a, b) => {
    const left = new Date(a.startedAt ?? '').getTime() || 0;
    const right = new Date(b.startedAt ?? '').getTime() || 0;
    return right - left;
  });
  $: orderedNights = nights.toSorted((a, b) => {
    const left = new Date(a.startedAt ?? '').getTime() || 0;
    const right = new Date(b.startedAt ?? '').getTime() || 0;
    return right - left;
  });
  $: activeSession =
    sessions.find((session) => session.id === activeSessionId && isActiveCaptureSession(session)) ??
    orderedSessions.find((session) => isActiveCaptureSession(session)) ??
    null;
  $: selectedSession =
    sessions.find((session) => session.id === selectedSessionId) ??
    activeSession ??
    orderedSessions[0] ??
    null;
  $: selectedLogicalSession = orderedNights.find((night) => night.id === selectedReportNightId) ?? orderedNights[0] ?? null;
  $: selectedReportUrl = selectedLogicalSession ? getReportUrl(selectedLogicalSession) : getReportUrl(selectedSession);
  $: activeJobs = jobs.filter((job) => isLiveJobKind(job.kind) && isActiveJobStatus(job.status));
  $: selectedLogicalParts = selectedLogicalSession ? partsForNight(selectedLogicalSession, sessions) : [];
  $: if (selectedLogicalParts.length > 0 && !selectedLogicalParts.some((part) => part.id === selectedSessionId)) {
    selectedSessionId = selectedLogicalParts[selectedLogicalParts.length - 1].id;
  }
  $: selectedAcquisitionPart = selectedLogicalParts.find((part) => part.id === selectedSessionId) ?? selectedLogicalParts[0] ?? null;
  $: if (selectedAcquisitionPart?.id !== recoveryErrorPartId) {
    recoveryErrorPartId = selectedAcquisitionPart?.id ?? '';
    repairError = '';
  }
  $: if (selectedAcquisitionPart) {
    void loadSelectedPartDetail(selectedAcquisitionPart.id);
  }
  $: selectedPartRecoveryJob = selectedAcquisitionPart
    ? jobs.find((job) => job.id === `${selectedAcquisitionPart.id}:assemble`) ?? null
    : null;
  $: selectedPartRecoveryJobActive = Boolean(selectedPartRecoveryJob && isActiveJobStatus(selectedPartRecoveryJob.status));
  $: selectedLogicalJobs = selectedLogicalSession ? jobsForSessions(selectedLogicalSession.partSessionIds, jobs, selectedLogicalSession.id) : [];
  $: selectedAnalysisRevision = completedAnalysisRevision(selectedLogicalJobs);
  $: selectedSessionRevision = sessionCatalogRevision(selectedLogicalSession, selectedLogicalParts);
  $: reportRequestKey = `${selectedReportUrl}|${selectedAnalysisRevision}|${selectedSessionRevision}|${reportRetryCount}`;
  $: reportFrameUrl = frameRequestUrl(selectedReportUrl, reportRequestKey);
  $: selectedNightActiveAnalysisJobs = selectedLogicalJobs.filter(
    (job) => job.kind.toLowerCase() === 'analysis' && isActiveJobStatus(job.status)
  );
  $: selectedStageValidation = latestStageValidation(selectedLogicalJobs);
  $: reconnectWaiting = Boolean(activeSession?.recordingProgress?.retryArmed || ['waiting_for_reconnect', 'reconnecting', 'retrying'].includes((activeSession?.recordingProgress?.reconnectState ?? '').toLowerCase()));
  $: mergeCandidates = orderedNights.filter((night) => night.id !== selectedLogicalSession?.id && compatibleNight(night, selectedLogicalSession));
  $: selectedNightAnalyzableParts = selectedLogicalParts.filter(isAnalyzablePart);
  $: analysisButtonText = analysisButtonLabel(selectedNightAnalyzableParts.length, selectedNightActiveAnalysisJobs.length);
  $: liveConnected = liveStatus === 'open';
  $: if (activeSession && activeSession.id !== liveSessionId) {
    liveSessionId = activeSession.id;
    samples = emptySamples();
    sampleCount = 0;
    sampleRate = null;
    batteryPercent = null;
    lastFrameAt = null;
    contactQuality = createUnknownContacts();
  }
  $: liveFresh = Boolean(activeSession && liveConnected && lastFrameAt !== null && nowMs - lastFrameAt <= LIVE_STALE_MS);
  $: displayedContacts = liveFresh ? contactQuality : createUnknownContacts();
  $: readyContactCount = CHANNELS.filter((channel) => displayedContacts[channel].state === 'good').length;
  $: liveStateLabel = describeLiveState(activeSession?.status ?? null, liveConnected, lastFrameAt, nowMs);
  $: latestFrameLabel = lastFrameAt ? `Last EEG ${new Date(lastFrameAt).toLocaleTimeString()}` : 'No EEG received';
  $: effectiveRecordingBoard = activeSession?.board ?? recordingBoard;
  $: effectiveRecordingPreset = activeSession?.preset ?? preset;
  $: selectedPreflightBoard = preflight?.boards.find((board) => board.board === effectiveRecordingBoard) ?? null;
  $: selectedBoardReadiness = boardReadiness(preflight, selectedPreflightBoard);
  $: workbenchHeadlineText = workbenchHeadline(
    initialLoading,
    bootstrapError,
    activeSession,
    activeCaptureHasSamples,
    recordingBoard,
    selectedBoardReadiness.blocking
  );
  $: boardDefaultPreset = defaultPresetForBoard(effectiveRecordingBoard);
  $: presetChoices = uniqueStrings([
    boardDefaultPreset,
    preflight?.defaultPreset,
    activeSession?.preset,
    preset,
    'p61',
    'p1041'
  ]);
  $: liveSampleCount = activeSession ? Math.max(activeSession.sampleCount ?? 0, sampleCount) : sampleCount;
  $: activeCaptureHasSamples = Boolean(activeSession && (liveFresh || liveSampleCount > 0 || activeSession.recordingProgress?.hasEegSamples));
  $: activeCaptureLabel = liveFresh ? 'Live capture confirmed' : activeCaptureHasSamples ? 'EEG captured · check stream status' : 'Waiting for first EEG samples';
  $: activeElapsedSeconds = activeSession ? elapsedSessionSeconds(activeSession, nowMs) : null;
  $: activeRecordingStatus = activeSession
    ? recorderStatusBySession[activeSession.id] ?? null
    : lastRecorderStatus;
  $: if (reportRequestKey !== lastReportRequestKey) {
    lastReportRequestKey = reportRequestKey;
    reportLoadState = 'loading';
    reportLoadError = '';
  }
  $: if (urlStateReady) {
    syncUiStateToUrl(appView, browserTab, selectedSessionId, selectedReportNightId);
  }

  onMount(() => {
    disposed = false;
    restoreUiStateFromUrl();
    urlStateReady = true;
    void initializeLocalSession();

    // Polling only refreshes what is on screen (recording runs in the backend), so skip ticks while
    // the tab is hidden and catch up as soon as it is shown again.
    sessionTimer = window.setInterval(() => {
      if (!document.hidden) void refreshSessions();
    }, 10000);

    progressTimer = window.setInterval(() => {
      if (document.hidden) return;
      nowMs = Date.now();
      void refreshProgress();
    }, 2500);

    const refreshWhenShown = () => {
      if (document.hidden) return;
      nowMs = Date.now();
      void refreshSessions();
      void refreshProgress();
    };
    document.addEventListener('visibilitychange', refreshWhenShown);

    return () => {
      disposed = true;
      document.removeEventListener('visibilitychange', refreshWhenShown);
      if (sessionTimer) {
        window.clearInterval(sessionTimer);
      }

      if (progressTimer) {
        window.clearInterval(progressTimer);
      }

      if (reconnectTimer) {
        window.clearTimeout(reconnectTimer);
      }

      if (statusRefreshTimer) {
        window.clearTimeout(statusRefreshTimer);
      }

      socket?.close();
    };
  });

  async function initializeLocalSession() {
    try {
      await ensureLocalToken();
      await refreshAll();
      initialLoading = false;
      bootstrapError = '';
      if (!disposed) connectLive();
    } catch (error) {
      initialLoading = false;
      bootstrapError = errorMessage(error);
    }
  }

  async function retryBootstrap() {
    initialLoading = true;
    bootstrapError = '';
    await initializeLocalSession();
  }

  function restoreUiStateFromUrl() {
    const params = new URLSearchParams(window.location.search);
    const view = params.get('view');
    const tab = params.get('tab');
    const session = params.get('session');
    const night = params.get('night');

    if (isAppView(view)) {
      appView = view;
    }
    if (isBrowserTab(tab)) {
      browserTab = tab;
    }
    if (session) {
      selectedSessionId = session;
    }
    if (night) {
      selectedReportNightId = night;
    }
  }

  function syncUiStateToUrl(view: AppView, tab: BrowserTab, sessionId: string, nightId: string) {
    const url = new URL(window.location.href);
    url.searchParams.set('view', view);
    url.searchParams.set('tab', tab);
    if (sessionId) {
      url.searchParams.set('session', sessionId);
    } else {
      url.searchParams.delete('session');
    }
    if (nightId) {
      url.searchParams.set('night', nightId);
    } else {
      url.searchParams.delete('night');
    }
    const next = `${url.pathname}${url.search}${url.hash}`;
    if (next !== lastSyncedUrl) {
      lastSyncedUrl = next;
      window.history.replaceState(null, '', next);
    }
  }

  function isAppView(value: string | null): value is AppView {
    return appViewOptions.includes(value as AppView);
  }

  function isBrowserTab(value: string | null): value is BrowserTab {
    return browserTabOptions.includes(value as BrowserTab);
  }

  function handleTabKeydown(
    event: KeyboardEvent,
    options: readonly string[],
    current: string,
    select: (value: string) => void
  ) {
    const key = event.key;
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(key)) {
      return;
    }

    event.preventDefault();
    const tablist = (event.currentTarget as HTMLElement).parentElement;
    const currentIndex = options.indexOf(current);
    const nextIndex = key === 'Home'
      ? 0
      : key === 'End'
        ? options.length - 1
        : (currentIndex + (key === 'ArrowRight' ? 1 : -1) + options.length) % options.length;
    const next = options[nextIndex];
    select(next);
    requestAnimationFrame(() => tablist?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus());
  }

  async function refreshAll() {
    busyAction = 'refresh';
    await Promise.allSettled([refreshSessions(), refreshProgress(), refreshPreflight()]);
    busyAction = '';
  }

  async function refreshSessions() {
    if (sessionsRefreshing || disposed) return;
    sessionsRefreshing = true;
    try {
      const catalog = await fetchSessionCatalog();
      const nextSessions = catalog.sessions;
      const nextNights = catalog.nights;
      sessions = nextSessions;
      nights = nextNights;
      if (selectedPartDetail) {
        const current = nextSessions.find((session) => session.id === selectedPartDetail?.id);
        if (!current || sessionRevision(current) !== sessionRevision(selectedPartDetail)) {
          delete selectedPartDetailCache[selectedPartDetail.id];
          selectedPartDetail = null;
        }
      }

      const recordingSession = nextSessions.find((session) => isActiveCaptureSession(session));
      activeSessionId = recordingSession?.id ?? '';
      const selectedCatalogSession = nextSessions.find((session) => session.id === selectedSessionId);
      const selectedSessionNightId = selectedCatalogSession?.logicalNightId ?? selectedCatalogSession?.id;
      selectedSessionId = nextSessions.some((session) => session.id === selectedSessionId)
        ? selectedSessionId
        : recordingSession?.id || nextSessions[0]?.id || '';
      selectedReportNightId = nextNights.some((night) => night.id === selectedReportNightId)
        ? selectedReportNightId
        : (selectedSessionNightId && nextNights.some((night) => night.id === selectedSessionNightId)
          ? selectedSessionNightId
          : nextNights.find((night) => recordingSession && night.partSessionIds.includes(recordingSession.id))?.id || nextNights[0]?.id || '');
      catalogError = '';
    } catch (error) {
      catalogError = errorMessage(error);
    } finally {
      sessionsRefreshing = false;
    }
  }

  async function loadSelectedPartDetail(sessionId: string) {
    const cached = selectedPartDetailCache[sessionId];
    if (cached) {
      selectedPartDetail = cached;
      selectedPartDetailError = '';
      selectedPartDetailLoadingId = '';
      return;
    }
    if (selectedPartDetailLoadingId === sessionId) return;
    const request = ++selectedPartDetailRequest;
    selectedPartDetailLoadingId = sessionId;
    selectedPartDetailError = '';
    try {
      const detail = await fetchSessionDetail(sessionId);
      if (request !== selectedPartDetailRequest || selectedSessionId !== sessionId) return;
      if (!detail) throw new Error('The selected part detail was unavailable.');
      selectedPartDetailCache = { ...selectedPartDetailCache, [sessionId]: detail };
      selectedPartDetail = detail;
    } catch (error) {
      if (request === selectedPartDetailRequest && selectedSessionId === sessionId) {
        selectedPartDetail = null;
        selectedPartDetailError = errorMessage(error);
      }
    } finally {
      if (request === selectedPartDetailRequest) selectedPartDetailLoadingId = '';
    }
  }

  async function refreshSelectedPartDetail() {
    const sessionId = selectedAcquisitionPart?.id;
    if (!sessionId) return;
    delete selectedPartDetailCache[sessionId];
    selectedPartDetail = null;
    await loadSelectedPartDetail(sessionId);
  }

  function retrySelectedPartDetail() {
    if (selectedAcquisitionPart) {
      delete selectedPartDetailCache[selectedAcquisitionPart.id];
      selectedPartDetail = null;
      void loadSelectedPartDetail(selectedAcquisitionPart.id);
    }
  }

  function sessionRevision(session: SessionRecord | SessionDetail) {
    return [session.status, session.startedAt, session.stoppedAt, session.error, session.recordingProgress?.lastSegmentIndex, session.reportUrl, session.artifactRevision].join('|');
  }

  function artifactGroup(kind: string) {
    const normalized = kind.toLowerCase();
    if (normalized.includes('checkpoint')) return 'Analysis & diagnostics';
    if (['brainflow_eeg_csv', 'brainflow_imu_csv', 'brainflow_ancillary_csv', 'eeg_edf'].includes(normalized)) return 'Capture';
    if (['metadata', 'manifest', 'signal_quality', 'quality'].some((item) => normalized.includes(item))) return 'Metadata & quality';
    return 'Analysis & diagnostics';
  }

  function artifactLabel(kind: string) {
    const labels: Record<string, string> = {
      brainflow_eeg_csv: 'Raw EEG samples',
      brainflow_imu_csv: 'Motion samples',
      brainflow_ancillary_csv: 'Ancillary samples',
      eeg_edf: 'EEG interchange file',
      signal_quality_json: 'Signal quality summary',
      metadata: 'Session metadata',
      report_html: 'Generated report',
      record_worker_log: 'Recorder diagnostic log',
      brainflow_eeg_checkpoint_segment: 'Recovery checkpoint'
    };
    return labels[kind.toLowerCase()] ?? (kind.trim().replace(/_/g, ' ') || 'Unknown artifact');
  }

  function formatBytes(value: number | null) {
    if (value === null || !Number.isFinite(value)) return 'Unknown size';
    if (value < 1024) return `${value} B`;
    if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
    if (value < 1024 * 1024 * 1024) return `${(value / (1024 * 1024)).toFixed(1)} MB`;
    return `${(value / (1024 * 1024 * 1024)).toFixed(1)} GB`;
  }

  async function refreshProgress() {
    if (jobsRefreshing || disposed) return;
    jobsRefreshing = true;
    try {
      const previousRevision = completedAnalysisRevision(selectedLogicalJobs);
      const previousRecoveryRevision = recoveryJobRevision(selectedPartRecoveryJob);
      const nextJobs = await fetchJobs();
      jobs = nextJobs;
      const nextRevision = selectedLogicalSession
        ? completedAnalysisRevision(jobsForSessions(selectedLogicalSession.partSessionIds, nextJobs, selectedLogicalSession.id))
        : previousRevision;
      if (selectedPartDetail && previousRevision !== nextRevision) {
        delete selectedPartDetailCache[selectedPartDetail.id];
        selectedPartDetail = null;
      }
      const nextRecoveryJob = selectedAcquisitionPart
        ? nextJobs.find((job) => job.id === `${selectedAcquisitionPart.id}:assemble`) ?? null
        : null;
      if (selectedPartDetail && previousRecoveryRevision !== recoveryJobRevision(nextRecoveryJob)) {
        const detailId = selectedPartDetail.id;
        delete selectedPartDetailCache[detailId];
        selectedPartDetail = null;
        void loadSelectedPartDetail(detailId);
      }
      jobsError = '';
    } catch (error) {
      jobsError = errorMessage(error);
    } finally {
      jobsRefreshing = false;
    }
  }

  async function refreshPreflight() {
    if (preflightRefreshing || disposed) return;
    preflightRefreshing = true;
    try {
      preflight = await fetchPreflight();
      preflightError = '';
    } catch (error) {
      preflightError = errorMessage(error);
    } finally {
      preflightRefreshing = false;
    }
  }

  async function handleStart() {
    busyAction = 'start';
    recorderError = '';

    try {
      const session = await startSession({
        label: sessionLabel.trim() || null,
        board: recordingBoard,
        preset: preset.trim() || null,
        serial_number: serialNumber.trim() || null,
        run_until_stopped: !recordingHasTimeLimit,
        safety_cap_s: recordingHasTimeLimit ? normalizedRecordingMinutes() * 60 : null,
        auto_analyze: true
      });

      if (session) {
        selectedSessionId = session.id;
        activeSessionId = session.id;
      }

      sessionLabel = '';
      await Promise.all([refreshSessions(), refreshProgress()]);
    } catch (error) {
      recorderError = errorMessage(error);
    } finally {
      busyAction = '';
    }
  }

  async function handleStop() {
    const targetId = activeSession?.id ?? selectedSession?.id;

    if (!targetId) {
      recorderError = 'Choose a session before stopping.';
      return;
    }

    busyAction = 'stop';
    recorderError = '';

    try {
      await stopSession(targetId);
      if (targetId === activeSessionId) {
        activeSessionId = '';
      }
      await Promise.all([refreshSessions(), refreshProgress()]);
    } catch (error) {
      recorderError = errorMessage(error);
    } finally {
      busyAction = '';
    }
  }

  async function handleAnalyze() {
    await handleAnalyzeNight();
  }

  async function handleAnalyzeNight() {
    const targetNight = selectedLogicalSession;
    if (!targetNight) {
      analysisError = 'Choose a night before analysis.';
      return;
    }

    if (selectedNightAnalyzableParts.length === 0) {
      analysisError = 'No recorded EEG parts are ready for analysis in this night.';
      return;
    }

    busyAction = 'analyze';
    analysisError = '';

    try {
      await analyzeNight(targetNight.id, { eeg: 'auto' });
      await Promise.all([refreshSessions(), refreshProgress()]);
    } catch (error) {
      analysisError = errorMessage(error);
    } finally {
      busyAction = '';
    }
  }

  async function handleAnalyzeSession(targetSession: SessionRecord | null) {
    const targetId = targetSession?.id ?? '';

    if (!targetId || !targetSession) {
      analysisError = 'Choose a recorder part before analysis.';
      return;
    }

    selectedSessionId = targetId;
    busyAction = 'analyze';
    analysisError = '';

    try {
      const targetNight = selectedLogicalSession;
      if (!targetNight) throw new Error('Choose a night before analysis.');
      await analyzeNight(targetNight.id, { eeg: 'auto' });
      await Promise.all([refreshSessions(), refreshProgress()]);
    } catch (error) {
      analysisError = errorMessage(error);
    } finally {
      busyAction = '';
    }
  }

  async function handleRepairSelectedPart() {
    const target = selectedAcquisitionPart;
    const detail = selectedPartDetail;
    if (!target || !detail?.repairAvailable) {
      repairError = 'Artifact recovery is not available for this part.';
      return;
    }

    busyAction = 'repair';
    repairError = '';
    try {
      const job = await assembleSession(target.id);
      if (!job) throw new Error('Recovery was accepted without a job response.');
      await Promise.all([refreshSessions(), refreshProgress()]);
      await refreshSelectedPartDetail();
    } catch (error) {
      repairError = errorMessage(error);
    } finally {
      busyAction = '';
    }
  }

  async function handleMergeNight() {
    if (!selectedLogicalSession || mergeCandidates.length === 0) return;
    busyAction = 'merge';
    analysisError = '';
    try {
      const merged = await mergeNights(selectedLogicalSession.id, [selectedMergeNightId]);
      await Promise.all([refreshSessions(), refreshProgress()]);
      if (merged) selectedReportNightId = merged.id;
      selectedMergeNightId = '';
    } catch (error) {
      analysisError = errorMessage(error);
    } finally {
      busyAction = '';
    }
  }

  function connectLive() {
    if (disposed || (socket && socket.readyState <= WebSocket.OPEN)) {
      return;
    }

    liveStatus = 'connecting';
    socket = new WebSocket(liveSocketUrl());

    socket.addEventListener('open', () => {
      liveStatus = 'open';
    });

    socket.addEventListener('message', (event) => {
      const statusEvent = parseRecordingStatusEvent(event.data);
      if (statusEvent) {
        handleRecordingStatus(statusEvent);
        return;
      }

      const frame = normalizeLiveFrame(event.data);
      if (!frame || !activeSession || frame.sessionId !== activeSession.id) {
        return;
      }

      if (frame.sessionId !== liveSessionId) {
        liveSessionId = frame.sessionId ?? '';
        samples = emptySamples();
        sampleCount = 0;
        contactQuality = createUnknownContacts();
      }
      if (!hasLiveSamples(frame.samples)) return;
      const receivedAt = Date.now();
      const sourceAt = frame.timestamp ? Date.parse(frame.timestamp) : receivedAt;
      lastFrameAt = Number.isFinite(sourceAt) ? Math.min(sourceAt, receivedAt) : receivedAt;
      batteryPercent = frame.batteryPercent ?? batteryPercent;
      sampleRate = frame.sampleRate ?? sampleRate;
      sampleCount = Math.max(sampleCount, frame.sampleCount ?? 0);
      activeSessionId = frame.sessionId ?? activeSessionId;
      samples = frame.samples;
      contactQuality = mergeContactQuality(contactQuality, frame.contactQuality);
    });

    socket.addEventListener('error', () => {
      liveStatus = 'error';
    });

    socket.addEventListener('close', () => {
      liveStatus = liveStatus === 'error' ? 'error' : 'closed';
      socket = null;
      if (!disposed) reconnectTimer = window.setTimeout(connectLive, 3000);
    });
  }

  function handleRecordingStatus(notice: RecordingStatusNotice) {
    recorderStatusBySession = {
      ...recorderStatusBySession,
      [notice.sessionId]: notice
    };
    lastRecorderStatus = notice;
    if (notice.restartedAs) {
      activeSessionId = notice.restartedAs;
    }
    scheduleStatusRefresh();
  }

  function scheduleStatusRefresh() {
    if (statusRefreshTimer) {
      window.clearTimeout(statusRefreshTimer);
    }
    statusRefreshTimer = window.setTimeout(() => {
      statusRefreshTimer = undefined;
      void Promise.allSettled([refreshSessions(), refreshProgress()]);
    }, 350);
  }

  function handleBoardChange(event: Event) {
    const nextBoard = (event.currentTarget as HTMLSelectElement).value;
    if (!isRecordingBoard(nextBoard)) {
      return;
    }

    recordingBoard = nextBoard;
    preset = defaultPresetForBoard(nextBoard);
  }

  function handlePresetInput(event: Event) {
    preset = (event.currentTarget as HTMLInputElement).value;
  }

  function useBoardDefaultPreset() {
    preset = boardDefaultPreset ?? defaultPreset(recordingBoard);
  }

  function normalizedRecordingMinutes() {
    const minutes = Number(recordingMinutes);
    if (!Number.isFinite(minutes)) {
      return defaultRecordingMinutes;
    }
    return Math.min(maxRecordingMinutes, Math.max(minRecordingMinutes, minutes));
  }

  function clampRecordingMinutes() {
    recordingMinutes = normalizedRecordingMinutes();
  }

  function defaultPreset(board: RecordingBoard) {
    if (board === 'muse-s-athena') {
      return 'p1041';
    }

    if (board === 'muse-s' || board === 'muse-s-bled' || board === 'synthetic-headband') {
      return 'p61';
    }

    return '';
  }

  function defaultPresetForBoard(board: string | null) {
    if (!board) {
      return preflight?.defaultPreset ?? defaultPreset(recordingBoard);
    }

    const boardDefault = preflight?.boards.find((item) => item.board === board)?.defaultPreset;
    if (boardDefault) {
      return boardDefault;
    }

    if (preflight?.defaultBoard === board && preflight.defaultPreset) {
      return preflight.defaultPreset;
    }

    return isRecordingBoard(board) ? defaultPreset(board) : '';
  }

  function isRecordingBoard(value: string | null): value is RecordingBoard {
    return recordingBoardOptions.some((option) => option.value === value);
  }

  function boardDisplayName(board: string | null) {
    if (!board) {
      return 'unknown board';
    }

    return (
      preflight?.boards.find((item) => item.board === board)?.label ??
      recordingBoardOptions.find((option) => option.value === board)?.label ??
      board
    );
  }

  function uniqueStrings(values: Array<string | null | undefined>) {
    return Array.from(new Set(values.map((value) => value?.trim()).filter(isNonEmptyString)));
  }

  function isNonEmptyString(value: string | undefined): value is string {
    return Boolean(value);
  }

  function parseRecordingStatusEvent(value: unknown): RecordingStatusNotice | null {
    const raw = typeof value === 'string' ? parseJsonObject(value) : value;
    if (!isUnknownRecord(raw) || raw.type !== 'recording_status') {
      return null;
    }

    const sessionId = stringValue(raw.session_id ?? raw.sessionId);
    if (!sessionId) {
      return null;
    }

    return {
      sessionId,
      status: stringValue(raw.status),
      error: stringValue(raw.error),
      message: stringValue(raw.message),
      at: stringValue(raw.at),
      restartedAs: stringValue(raw.restarted_as ?? raw.restartedAs),
      timing: isUnknownRecord(raw.timing) ? raw.timing : null
    };
  }

  function parseJsonObject(value: string): unknown {
    try {
      return JSON.parse(value) as unknown;
    } catch {
      return null;
    }
  }

  function isUnknownRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value);
  }

  function stringValue(value: unknown) {
    if (typeof value === 'string' && value.trim()) {
      return value;
    }
    if (typeof value === 'number' && Number.isFinite(value)) {
      return String(value);
    }
    return null;
  }

  function numberValue(value: unknown) {
    if (typeof value === 'number' && Number.isFinite(value)) {
      return value;
    }
    if (typeof value === 'string' && value.trim()) {
      const parsed = Number(value);
      return Number.isFinite(parsed) ? parsed : null;
    }
    return null;
  }

  function mergeContactQuality(
    current: Record<MuseChannel, ContactQuality>,
    next: Partial<Record<MuseChannel, ContactQuality>>
  ) {
    const merged = { ...current };

    for (const channel of CHANNELS) {
      if (next[channel]) {
        merged[channel] = next[channel] as ContactQuality;
      }
    }

    return merged;
  }

  function createUnknownContacts(): Record<MuseChannel, ContactQuality> {
    return {
      TP9: unknownContactQuality(),
      AF7: unknownContactQuality(),
      AF8: unknownContactQuality(),
      TP10: unknownContactQuality()
    };
  }

  function isRecordingStatus(status: string) {
    return ['starting', 'recording', 'stopping', 'assembling', 'running', 'active', 'started'].includes(status.toLowerCase());
  }

  function isActiveCaptureSession(session: SessionRecord) {
    return isRecordingStatus(session.status) || session.recordingProgress?.retryArmed === true;
  }

  function isSyntheticBoard(board: string | null | undefined) {
    return board === 'synthetic' || board === 'synthetic-headband';
  }

  function workbenchHeadline(
    loading: boolean,
    bootstrapFailure: string,
    session: SessionRecord | null,
    captureHasSamples: boolean,
    board: string,
    setupBlocking: boolean
  ) {
    if (loading) return 'Preparing the lab';
    if (bootstrapFailure) return 'Setup needs attention';
    if (session?.status === 'assembling') return 'Saving recording artifacts';
    if (session?.status === 'stopping') return 'Stopping recording';
    if (session && !captureHasSamples) return 'Waiting for first EEG samples';
    if (session) return 'Recording in progress';
    if (setupBlocking) return 'Recorder setup needs attention';
    if (isSyntheticBoard(board)) return 'Ready for a new synthetic session';
    return 'Static setup passed — Start to verify the headset';
  }

  function isLiveJobKind(kind: string) {
    return ['recording', 'analysis'].includes(kind.toLowerCase());
  }

  function isActiveJobStatus(status: string) {
    return ['queued', 'recording', 'running', 'active', 'started', 'analyzing', 'processing'].includes(status.toLowerCase());
  }

  function isSuccessfulAnalysisStatus(status: string) {
    return ['completed', 'complete', 'done', 'finished', 'succeeded', 'success'].includes(status.toLowerCase());
  }

  function completedAnalysisRevision(analysisJobs: JobRecord[]) {
    const completed = analysisJobs.filter(
      (job) => job.kind.toLowerCase() === 'analysis' && isSuccessfulAnalysisStatus(job.status)
    );
    if (completed.length === 0) {
      return '0';
    }

    const newest = completed.toSorted((left, right) => {
      const leftTime = Date.parse(left.finishedAt ?? left.updatedAt ?? '') || 0;
      const rightTime = Date.parse(right.finishedAt ?? right.updatedAt ?? '') || 0;
      if (leftTime !== rightTime) {
        return leftTime - rightTime;
      }
      const idOrder = left.id.localeCompare(right.id);
      return idOrder || left.status.localeCompare(right.status);
    })[completed.length - 1];

    return `${completed.length}:${newest.finishedAt ?? newest.updatedAt ?? ''}:${newest.id}:${newest.status}`;
  }

  function sessionCatalogRevision(night: SessionRecord | null, parts: SessionRecord[]) {
    if (!night) {
      return '0';
    }

    const partRevision = parts
      .toSorted((left, right) => left.id.localeCompare(right.id))
      .map((part) => [
        part.id,
        part.status,
        part.startedAt,
        part.stoppedAt,
        part.durationSeconds,
        part.recordedDurationSeconds,
        part.wallClockDurationSeconds,
        part.coverageFraction,
        part.sampleCount,
        part.error,
        part.recordingProgress?.phase,
        part.recordingProgress?.lastSegmentIndex,
        part.recordingProgress?.segmentSampleCount,
        part.recordingProgress?.hasDefaultSegments,
        part.recordingProgress?.hasEegSamples
      ].join(':'))
      .join('|');
    const nightRevision = [
      night.id,
      night.status,
      night.startedAt,
      night.stoppedAt,
      night.durationSeconds,
      night.recordedDurationSeconds,
      night.wallClockDurationSeconds,
      night.coverageFraction,
      night.partCount,
      night.failedPartCount,
      night.reportUrl,
      partRevision
    ].join('|');

    return `${parts.length}:${revisionHash(nightRevision)}`;
  }

  function revisionHash(value: string) {
    let hash = 2166136261;
    for (let index = 0; index < value.length; index += 1) {
      hash ^= value.charCodeAt(index);
      hash = Math.imul(hash, 16777619);
    }
    return (hash >>> 0).toString(16);
  }

  function isAnalyzablePart(session: SessionRecord) {
    const normalized = session.status.toLowerCase();
    if (['starting', 'recording', 'stopping', 'assembling'].includes(normalized)) {
      return false;
    }
    return ['finished', 'done', 'complete', 'partial', 'failed'].includes(normalized) && (
      ['finished', 'done', 'complete'].includes(normalized) ||
      Boolean(session.recordingProgress?.hasEegSamples) ||
      (session.sampleCount ?? 0) > 0 ||
      (session.recordedDurationSeconds ?? 0) >= 30
    );
  }

  function recoveryJobRevision(job: JobRecord | null) {
    if (!job) return '0';
    return `${job.id}:${job.status}:${job.updatedAt ?? job.finishedAt ?? job.createdAt ?? ''}`;
  }

  function isBusy(action: BusyAction) {
    return busyAction === action;
  }

  function errorMessage(error: unknown) {
    return error instanceof Error ? error.message : 'Request failed.';
  }

  function statusClass(status: string) {
    const normalized = status.toLowerCase();

    if (['recording', 'running', 'active', 'started', 'open'].includes(normalized)) {
      return 'border-emerald-200 bg-emerald-50 text-emerald-700';
    }

    if (['queued', 'analyzing', 'processing', 'connecting', 'warning', 'fragmented'].includes(normalized)) {
      return 'border-amber-200 bg-amber-50 text-amber-700';
    }

    if (['failed', 'error', 'poor'].includes(normalized)) {
      return 'border-red-200 bg-red-50 text-red-700';
    }

    return 'border-slate-200 bg-slate-100 text-slate-700';
  }

  function statusLabel(status: string) {
    const normalized = status.toLowerCase();
    if (normalized === 'finished' || normalized === 'done' || normalized === 'complete') {
      return 'Complete';
    }
    if (normalized === 'fragmented') {
      return 'Finished with gaps';
    }
    if (normalized === 'starting' || normalized === 'recording' || normalized === 'stopping' || normalized === 'assembling') {
      return 'Recording';
    }
    if (normalized === 'partial') {
      return 'Partial';
    }
    if (normalized === 'failed' || normalized === 'error') {
      return 'Failed';
    }
    return status;
  }

  function contactClass(state: string) {
    if (state === 'good') {
      return 'bg-emerald-600';
    }

    if (state === 'ok') {
      return 'bg-amber-500';
    }

    if (state === 'poor') {
      return 'bg-red-600';
    }

    return 'bg-slate-400';
  }

  function formatDate(value: string | null) {
    if (!value) {
      return 'Not recorded';
    }

    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
  }

  function formatSessionOption(session: SessionRecord) {
    const label = session.label ? `${session.label} · ` : '';
    return `${label}${formatDate(session.startedAt)} · ${formatDuration(session.durationSeconds)}`;
  }

  function jobsForSession(sessionId: string, sourceJobs: JobRecord[]) {
    return jobsForSessions([sessionId], sourceJobs);
  }

  function jobsForSessions(sessionIds: string[], sourceJobs: JobRecord[], nightId?: string) {
    const ids = new Set(sessionIds);
    return sourceJobs
      .filter((job) => job.sessionId !== null && (ids.has(job.sessionId) || job.sessionId === nightId))
      .sort((a, b) => {
        const left = new Date(a.updatedAt ?? a.createdAt ?? '').getTime() || 0;
        const right = new Date(b.updatedAt ?? b.createdAt ?? '').getTime() || 0;
        return right - left;
      });
  }

  function compatibleNight(left: SessionRecord, right: SessionRecord | null) {
    return Boolean(right && left.board === right.board && left.preset === right.preset && !isActiveCaptureSession(left));
  }

  function partsForNight(night: SessionRecord, sourceSessions: SessionRecord[]) {
    if (night.partSummaries.length > 0) {
      return night.partSummaries;
    }

    const byId = new Map(sourceSessions.map((session) => [session.id, session]));
    return night.partSessionIds.map((id) => byId.get(id)).filter((session): session is SessionRecord => session !== undefined);
  }

  function formatDuration(seconds: number | null) {
    if (seconds === null) {
      return 'Unknown';
    }

    const rounded = Math.max(0, Math.round(seconds));
    const hours = Math.floor(rounded / 3600);
    const minutes = Math.floor((rounded % 3600) / 60);
    const remainder = rounded % 60;
    if (hours > 0) {
      return `${hours}h ${minutes}m`;
    }
    if (minutes > 0) {
      return `${minutes}m ${remainder}s`;
    }
    return `${remainder}s`;
  }

  function partFailureSummary(session: SessionRecord) {
    if (session.partCount <= 1) {
      return '1 recorder part';
    }
    if (session.failedPartCount === 0) {
      return 'No failed parts';
    }
    if (session.failedPartCount === 1) {
      return '1 failed part';
    }
    return `${session.failedPartCount} failed parts`;
  }

  function restartSummary(event: RestartEvent | null) {
    if (!event) {
      return '';
    }
    const timing = formatTimingEvidence(event.timing);
    const target = `Restarted as ${event.restartedAs}`;
    return timing ? `${target} · ${timing}` : target;
  }

  function jobRestartSummary(job: JobRecord) {
    if (!job.recordingRestart) {
      return '';
    }
    return restartSummary(job.recordingRestart);
  }

  function recordingStatusSummary(notice: RecordingStatusNotice | null) {
    if (!notice) {
      return '';
    }
    const label = notice.message ?? notice.error ?? notice.status ?? 'Recorder status';
    const timing = formatTimingEvidence(notice.timing);
    if (notice.restartedAs) {
      return timing ? `${label} · restarted as ${notice.restartedAs} · ${timing}` : `${label} · restarted as ${notice.restartedAs}`;
    }
    return timing ? `${label} · ${timing}` : label;
  }

  function formatTimingEvidence(timing: Record<string, unknown> | null) {
    if (!timing) {
      return '';
    }
    const phase = stringValue(timing.startup_phase);
    const phaseElapsed = numberValue(timing.startup_phase_elapsed_s);
    const sinceDefault = numberValue(timing.seconds_since_last_default_progress);
    const parentHandled = numberValue(timing.parent_recovery_request_to_parent_handled_s);
    const parts = [
      phase ? phase.replace(/_/g, ' ') : '',
      phaseElapsed !== null ? `${phaseElapsed.toFixed(1)}s startup phase` : '',
      sinceDefault !== null ? `${sinceDefault.toFixed(1)}s since default EEG` : '',
      parentHandled !== null ? `${parentHandled.toFixed(1)}s parent handling` : ''
    ].filter(Boolean);
    return parts.join(' · ');
  }

  function acquisitionEvidenceSummary(progress: RecordingProgress | null) {
    if (!progress) {
      return '';
    }
    const parts = [
      progress.phase ? progress.phase.replace(/_/g, ' ') : '',
      progress.streamStarted === true ? 'stream started' : progress.streamStarted === false ? 'stream not started' : '',
      progress.connected === true ? 'connected' : '',
      progress.latestSampleCount !== null ? `${progress.latestSampleCount.toLocaleString()} EEG samples` : '',
      progress.lastSegmentIndex !== null ? `segment ${progress.lastSegmentIndex}` : '',
      progress.firstSampleElapsedSeconds !== null && progress.lastSampleElapsedSeconds !== null
        ? `${progress.firstSampleElapsedSeconds.toFixed(1)}-${progress.lastSampleElapsedSeconds.toFixed(1)}s samples`
        : '',
      progress.evidenceSource ? progress.evidenceSource.replace(/_/g, ' ') : ''
    ].filter(Boolean);
    return parts.join(' · ');
  }

  function elapsedSessionSeconds(session: SessionRecord, currentMs: number) {
    if (session.startedAt) {
      const startedMs = new Date(session.startedAt).getTime();
      if (Number.isFinite(startedMs)) {
        return Math.max(0, (currentMs - startedMs) / 1000);
      }
    }

    return session.durationSeconds;
  }

  function formatElapsedMinutes(seconds: number | null) {
    if (seconds === null) {
      return '-- min';
    }

    const minutes = seconds / 60;
    if (minutes < 10) {
      return `${minutes.toFixed(1)} min`;
    }

    return `${Math.round(minutes)} min`;
  }

  function formatMetric(value: number | null) {
    return value === null ? '--' : value.toLocaleString();
  }

  function progressLabel(value: number | null) {
    return value === null ? '--' : `${Math.round(value)}%`;
  }

  function preflightSummary(status: PreflightStatus | null, board: PreflightBoard | null) {
    if (!status) {
      return 'Preflight unavailable';
    }

    const boardLabel = board ? `${board.label} ${board.boardId === null ? '--' : `#${board.boardId}`}` : recordingBoard;
    const version = status.brainflowVersion ?? 'unknown BrainFlow';
    const presets = board ? Object.keys(board.channelMap).length : 0;
    return `${version} / ${boardLabel} / ${presets} presets`;
  }

  function boardReadiness(status: PreflightStatus | null, board: PreflightBoard | null) {
    if (!status || !board) return { label: 'Checking setup', reason: 'Run a preflight recheck.', blocking: true, tone: 'unknown' };
    if (!board.available || !board.staticUsable) return { label: 'Board unavailable', reason: 'BrainFlow has no usable descriptor for this board.', blocking: true, tone: 'warning' };
    if (board.supportCategory === 'synthetic') return { label: 'Static checks passed', reason: 'Synthetic data is available; no headset connection is required.', blocking: false, tone: 'open' };
    if (board.supportCategory === 'dongle-dependent') return { label: 'Needs BLED112 setup', reason: 'This board requires a configured BLED112 dongle.', blocking: true, tone: 'warning' };
    if (status.launcherContext !== 'active') return { label: 'Open the launcher', reason: 'Native Muse Bluetooth capture requires the launcher-owned backend context.', blocking: true, tone: 'warning' };
    if (board.supportCategory === 'diagnostic') return { label: 'Static checks passed', reason: 'Diagnostic path only; connection and samples are checked after Start.', blocking: false, tone: 'warning' };
    return { label: 'Static checks passed', reason: 'Connection and live samples are checked only after Start.', blocking: false, tone: 'open' };
  }

  function analysisScopeSummary(night: SessionRecord | null, nightJobs: JobRecord[], analyzableParts: SessionRecord[]) {
    if (!night) {
      return 'No night selected';
    }

    const runs = nightJobs.filter((job) => job.kind.toLowerCase() === 'analysis').length;
    return `${formatSessionOption(night)} · ${analyzableParts.length}/${night.partCount} parts ready · ${runs} analysis jobs`;
  }

  function analysisButtonLabel(analyzablePartCount: number, activeAnalysisJobCount: number) {
    if (isBusy('analyze')) {
      return 'Queued';
    }

    if (activeAnalysisJobCount > 0) {
      return 'Analysis running';
    }

    if (analyzablePartCount === 0) {
      return 'No recorded EEG';
    }

    return 'Analyze night';
  }

  function latestStageValidation(analysisJobs: JobRecord[]) {
    const completed = analysisJobs
      .filter((job) => job.kind.toLowerCase() === 'analysis' && job.stageValidation)
      .sort((left, right) => Date.parse(right.finishedAt ?? right.updatedAt ?? '') - Date.parse(left.finishedAt ?? left.updatedAt ?? ''));
    const status = completed[0]?.stageValidation?.status;
    return typeof status === 'string' ? status : null;
  }

  /**
   * Size a same-origin report iframe to its content. The report's <html> has auto height, so its
   * border box tracks the content (growing and shrinking as sections open/close) and does not
   * feed back from the iframe's own height.
   */
  function reportFrameAutoHeight(frame: HTMLIFrameElement) {
    let observer: ResizeObserver | null = null;
    const setHeight = (contentHeight: number) => {
      frame.style.height = `${Math.max(REPORT_FRAME_MIN_HEIGHT, Math.ceil(contentHeight)) + 24}px`;
    };

    const observeDocument = () => {
      observer?.disconnect();
      observer = null;
      setHeight(0);
      const document = frame.contentDocument;
      const view = frame.contentWindow as (Window & typeof globalThis) | null;
      if (!document || !view || !document.contentType.toLowerCase().includes('html')) {
        return; // handleReportLoad reports these as load errors.
      }
      observer = new view.ResizeObserver(([entry]) => setHeight(entry.borderBoxSize[0].blockSize));
      observer.observe(document.documentElement);
    };

    setHeight(0);
    frame.addEventListener('load', observeDocument);
    return {
      destroy() {
        frame.removeEventListener('load', observeDocument);
        observer?.disconnect();
      }
    };
  }

  function handleReportLoad(event: Event) {
    const document = (event.currentTarget as HTMLIFrameElement).contentDocument;
    if (!document) {
      reportLoadError = 'The report frame could not be read. It must be served by this Lab Center; reload the page.';
      reportLoadState = 'error';
      return;
    }

    const contentType = document.contentType.toLowerCase();
    if (!contentType.includes('html')) {
      reportLoadError = contentType.includes('json')
        ? reportErrorMessage(document.body?.textContent ?? '')
        : 'The report response was not HTML.';
      reportLoadState = 'error';
      return;
    }

    reportLoadError = '';
    reportLoadState = 'ready';
  }

  function reportErrorMessage(text: string) {
    try {
      const parsed = JSON.parse(text) as { error?: unknown };
      if (typeof parsed.error === 'string' && parsed.error) {
        return parsed.error;
      }
    } catch {
      // Not JSON: report the raw response below.
    }
    return `Unexpected report response: ${text.slice(0, 200)}`;
  }

  function retryReport() {
    reportRetryCount += 1;
  }

  function frameRequestUrl(reportUrl: string, requestKey: string) {
    if (!reportUrl) {
      return '';
    }

    const hashIndex = reportUrl.indexOf('#');
    const base = hashIndex === -1 ? reportUrl : reportUrl.slice(0, hashIndex);
    const hash = hashIndex === -1 ? '' : reportUrl.slice(hashIndex);
    const separator = base.includes('?') ? '&' : '?';
    return `${base}${separator}msl_report_revision=${encodeURIComponent(requestKey)}${hash}`;
  }


</script>

<svelte:head>
  <title>Muse Sleep Lab Center</title>
</svelte:head>

<main class="min-h-dvh bg-slate-100 text-slate-950">
  {#if quietMode}
    <div class="min-h-dvh bg-slate-950 p-5 sm:p-12">
      <div class="mx-auto max-w-4xl">
        <QuietCapture status={liveStateLabel} sessionLabel={activeSession?.label ?? selectedSession?.label ?? ''}
          elapsed={formatElapsedMinutes(activeElapsedSeconds)} durableSamples={liveSampleCount}
          lastSampleAt={lastFrameAt} {nowMs} battery={batteryPercent} stopDisabled={busyAction !== '' || !activeSession || activeSession.status === 'assembling'}
          error={recorderError || catalogError || jobsError || activeSession?.error || ''}
          active={Boolean(activeSession)} fresh={liveFresh} on:stop={handleStop} on:exit={() => quietMode = false} />
      </div>
    </div>
  {:else}
  <div class="mx-auto grid min-h-dvh w-full max-w-[1600px] bg-slate-50 lg:grid-cols-[15rem_minmax(0,1fr)]">
    <header class="flex flex-col bg-slate-950 p-4 text-white sm:p-5 lg:sticky lg:top-0 lg:h-dvh lg:p-6">
      <div class="min-w-0">
        <div class="flex items-center gap-3">
          <span class="grid size-10 shrink-0 place-items-center rounded-xl bg-blue-500 text-white shadow-lg shadow-blue-950/30">
            <MoonStar size={20} aria-hidden="true" />
          </span>
          <div class="min-w-0">
            <p class="text-sm font-medium text-slate-400 text-pretty">Muse Sleep Lab</p>
            <h1 class="truncate text-lg font-semibold text-white">Local research console</h1>
          </div>
        </div>
        <p class="mt-4 hidden text-sm leading-6 text-slate-400 text-pretty lg:block">
          Private acquisition, signal review, and research-oriented sleep staging on this Mac.
        </p>
      </div>

      <div class="mt-4 flex flex-wrap items-center gap-2 lg:mt-8 lg:flex-col lg:items-stretch">
        <div class="grid grid-cols-2 rounded-xl bg-slate-900 p-1" role="tablist" aria-label="Main sections">
          <button
            type="button"
            id="tab-workbench"
            role="tab"
            aria-selected={appView === 'lab'}
            aria-controls="panel-workbench"
            tabindex={appView === 'lab' ? 0 : -1}
            class={cn(
              'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg px-3 py-2 text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-400',
              appView === 'lab' ? 'bg-white text-slate-950 shadow-sm' : 'text-slate-400 hover:bg-slate-800 hover:text-white'
            )}
            on:keydown={(event) => handleTabKeydown(event, appViewOptions, appView, (value) => (appView = value as AppView))}
            on:click={() => (appView = 'lab')}
          >
            <Activity size={16} aria-hidden="true" />
            Workbench
          </button>
          <button
            type="button"
            id="tab-archive"
            role="tab"
            aria-selected={appView === 'sessions'}
            aria-controls="panel-archive"
            tabindex={appView === 'sessions' ? 0 : -1}
            class={cn(
              'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg px-3 py-2 text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-400',
              appView === 'sessions' ? 'bg-white text-slate-950 shadow-sm' : 'text-slate-400 hover:bg-slate-800 hover:text-white'
            )}
            on:keydown={(event) => handleTabKeydown(event, appViewOptions, appView, (value) => (appView = value as AppView))}
            on:click={() => (appView = 'sessions')}
          >
            <Archive size={16} aria-hidden="true" />
            Results
          </button>
        </div>
        <span class={cn('inline-flex min-h-10 items-center gap-2 rounded-xl border px-3 py-2 text-sm font-medium lg:mt-3', statusClass(liveStatus))}>
          {#if liveConnected}
            <Wifi size={16} aria-hidden="true" />
          {:else}
            <WifiOff size={16} aria-hidden="true" />
          {/if}
          {liveStateLabel}
        </span>
        <span class="inline-flex min-h-10 items-center gap-2 rounded-xl border border-slate-800 bg-slate-900 px-3 py-2 text-sm font-medium text-slate-300">
          <BatteryMedium size={16} aria-hidden="true" />
          <span class="tabular-nums">{batteryPercent === null ? '--' : `${Math.round(batteryPercent)}%`}</span>
        </span>
        <span class="inline-flex min-h-10 items-center gap-2 rounded-xl border border-slate-800 bg-slate-900 px-3 py-2 text-sm font-medium text-slate-300 tabular-nums">
          <Radio size={16} aria-hidden="true" />
          {formatMetric(liveSampleCount)} durable samples{activeSession ? ` · ${formatElapsedMinutes(activeElapsedSeconds)} elapsed` : ''}
        </span>
        <span class="inline-flex min-h-10 items-center gap-2 rounded-xl border border-slate-800 bg-slate-900 px-3 py-2 text-sm font-medium text-slate-300 tabular-nums">
          <Gauge size={16} aria-hidden="true" />
          {sampleRate === null ? '-- Hz' : `${sampleRate} Hz`}
        </span>
        <button
          type="button"
          class="inline-flex min-h-11 items-center justify-center gap-2 rounded-xl border border-slate-700 bg-slate-900 px-3 py-2 text-sm font-medium text-slate-200 hover:bg-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-400 disabled:cursor-not-allowed disabled:opacity-50 lg:mt-auto"
          on:click={refreshAll}
          disabled={busyAction !== ''}
        >
          <RefreshCw size={16} aria-hidden="true" />
          Refresh
        </button>
      </div>
      <div class="mt-4 hidden border-t border-slate-800 pt-4 lg:block">
        <div class="flex items-start gap-2 text-xs leading-5 text-slate-500">
          <ShieldCheck size={15} aria-hidden="true" class="mt-0.5 shrink-0" />
          <p class="text-pretty">Local-only data. Sleep staging is experimental and non-clinical.</p>
        </div>
      </div>
    </header>

    <div class="min-w-0 p-4 sm:p-6 lg:p-8">
    {#if initialLoading}
      <p class="mb-5 rounded-xl border border-blue-200 bg-blue-50 px-4 py-3 text-sm text-blue-900 text-pretty" aria-live="polite">
        Preparing the local lab and checking available data…
      </p>
    {/if}
    {#if bootstrapError}
      <div class="mb-5 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900" role="alert">
        <p>Local lab setup could not be completed: {bootstrapError}</p>
        <button type="button" class="mt-2 rounded border border-amber-300 bg-white px-3 py-1.5 text-xs font-semibold hover:bg-amber-100" on:click={retryBootstrap} disabled={initialLoading}>Retry setup</button>
      </div>
    {/if}
    {#if catalogError}
      <p class="mb-5 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900 text-pretty" aria-live="polite">
        Session catalog unavailable: {catalogError}
      </p>
    {/if}
    {#if jobsError}
      <p class="mb-5 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900 text-pretty" aria-live="polite">
        Job status unavailable: {jobsError}
      </p>
    {/if}
    {#if preflightError}
      <p class="mb-5 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900 text-pretty" aria-live="polite">
        Recorder setup check unavailable: {preflightError}
      </p>
    {/if}

    <div class="mb-6 flex flex-col gap-4 border-b border-slate-200 pb-6 sm:flex-row sm:items-end sm:justify-between">
      <div class="min-w-0">
        <p class="inline-flex items-center gap-2 text-sm font-medium text-blue-700">
          {#if appView === 'lab'}
            <FlaskConical size={16} aria-hidden="true" />
            Acquisition console
          {:else}
            <Database size={16} aria-hidden="true" />
            Night results
          {/if}
        </p>
        <h2 class="mt-2 text-balance text-3xl font-semibold text-slate-950 sm:text-4xl">
          {appView === 'lab' ? workbenchHeadlineText : 'Review results'}
        </h2>
        <p class="mt-2 max-w-3xl text-sm leading-6 text-slate-600 text-pretty">
          {appView === 'lab'
            ? 'Configure the recorder, verify live signal quality, and monitor acquisition without leaving the workbench.'
            : 'Inspect night coverage, recorder parts, processing jobs, and research-only analysis reports.'}
        </p>
      </div>
      <div class="grid grid-cols-3 gap-2 sm:w-auto">
        <div class="rounded-xl border border-slate-200 bg-white px-3 py-2 shadow-sm">
          <p class="text-xs text-slate-500">Stream</p>
          <p class="mt-1 text-sm font-semibold text-slate-900">{liveStateLabel}</p>
        </div>
        <div class="rounded-xl border border-slate-200 bg-white px-3 py-2 shadow-sm">
          <p class="text-xs text-slate-500">Signal quality</p>
          <p class="mt-1 text-sm font-semibold text-slate-900 tabular-nums">{liveFresh ? `${readyContactCount}/4 good` : 'Unknown'}</p>
        </div>
        <div class="rounded-xl border border-slate-200 bg-white px-3 py-2 shadow-sm">
          <p class="text-xs text-slate-500">Active jobs</p>
          <p class="mt-1 text-sm font-semibold text-slate-900 tabular-nums">{activeJobs.length}</p>
        </div>
      </div>
    </div>

    {#if appView === 'lab'}
    <div id="panel-workbench" role="tabpanel" aria-labelledby="tab-workbench" tabindex="0" class="grid grid-cols-1 gap-5 lg:grid-cols-12">
      <section
        class={cn(
          'rounded-2xl border bg-white p-4 shadow-sm sm:p-5 lg:order-2 lg:col-span-4',
          activeSession ? 'order-2' : 'order-1',
          activeSession ? 'border-emerald-300 shadow-emerald-950/5' : 'border-slate-200'
        )}
      >
        <div class="flex items-start justify-between gap-3">
          <div>
            <h2 class="text-balance text-lg font-semibold text-slate-950">Recorder</h2>
            <p class="mt-0.5 text-xs text-slate-600 text-pretty">Capture only; analysis is selected-session work below.</p>
          </div>
          <StatusBadge label={activeSession?.status ?? 'idle'} toneClass={statusClass(activeSession?.status ?? 'idle')} />
        </div>

        {#if activeSession}
          <div class={cn('mt-3 rounded border px-3 py-2', liveFresh ? 'border-emerald-200 bg-emerald-50' : 'border-amber-200 bg-amber-50')}>
            <div class="flex items-start justify-between gap-3">
              <div class="min-w-0">
                <p class={cn('text-sm font-semibold', liveFresh ? 'text-emerald-900' : 'text-amber-900')}>{activeCaptureLabel}</p>
                <p class={cn('mt-0.5 truncate text-xs', liveFresh ? 'text-emerald-800' : 'text-amber-800')}>
                  {activeSession.label ?? activeSession.id}
                </p>
              </div>
              <span class="shrink-0 rounded border border-slate-200 bg-white px-2 py-1 text-xs font-medium text-slate-800">
                {boardDisplayName(activeSession.board)}
              </span>
            </div>
            <div class={cn('mt-2 grid grid-cols-2 gap-2 text-xs', liveFresh ? 'text-emerald-900' : 'text-amber-900')}>
              <span class="truncate">{activeSession.board ?? 'unknown board'} {effectiveRecordingPreset ?? ''}</span>
              <span class="text-right tabular-nums">{formatMetric(liveSampleCount)} durable samples</span>
              <span class="truncate">{liveStateLabel}</span>
              <span class="text-right tabular-nums">{formatElapsedMinutes(activeElapsedSeconds)}</span>
            </div>
            {#if activeRecordingStatus}
              <p class="mt-2 rounded border border-slate-200 bg-white px-2 py-1 text-xs text-slate-800 text-pretty">
                {recordingStatusSummary(activeRecordingStatus)}
              </p>
            {/if}
            {#if reconnectWaiting}
              <p class="mt-2 rounded border border-amber-300 bg-amber-100 px-2 py-1 text-xs font-medium text-amber-950" role="status" aria-live="polite">
                Waiting for Muse reconnection{activeSession.recordingProgress?.reconnectAttempt ? ` · attempt ${activeSession.recordingProgress.reconnectAttempt}` : ''}. Durable EEG is preserved; you can end the night at any time.
              </p>
            {/if}
          </div>
        {/if}

        <div class="mt-3 grid gap-2">
          <label class="grid gap-1 text-sm font-medium text-slate-700">
            Session label
            <input
              bind:value={sessionLabel}
              name="session-label"
              autocomplete="off"
              spellcheck={false}
              class="rounded border border-slate-300 bg-white px-3 py-1.5 text-slate-950 placeholder:text-slate-400 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600"
              placeholder="nap, overnight, recovery…"
            />
          </label>

          <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <label class="grid gap-1 text-sm font-medium text-slate-700">
              Board
              <select
                value={effectiveRecordingBoard}
                name="recording-board"
                class="rounded border border-slate-300 bg-white px-3 py-1.5 text-slate-950 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 disabled:bg-slate-100 disabled:text-slate-600"
                on:change={handleBoardChange}
                disabled={Boolean(activeSession)}
              >
                {#if activeSession?.board && !isRecordingBoard(activeSession.board)}
                  <option value={activeSession.board}>{activeSession.board}</option>
                {/if}
                {#each recordingBoardOptions as option}
                  <option value={option.value}>{option.label}</option>
                {/each}
              </select>
            </label>

            <div class="grid gap-1 text-sm font-medium text-slate-700">
              <span class="flex items-center justify-between gap-2">
                <label for="recording-preset">BrainFlow preset</label>
                {#if boardDefaultPreset}
                  <button
                    type="button"
                    class="rounded border border-slate-300 bg-white px-2 py-0.5 text-xs font-medium text-slate-700 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 disabled:cursor-not-allowed disabled:text-slate-400"
                    on:click={useBoardDefaultPreset}
                    disabled={Boolean(activeSession)}
                  >
                    Default {boardDefaultPreset}
                  </button>
                {/if}
              </span>
              <input
                id="recording-preset"
                name="recording-preset"
                value={effectiveRecordingPreset}
                list="preset-options"
                autocomplete="off"
                spellcheck={false}
                class="rounded border border-slate-300 bg-white px-3 py-1.5 text-slate-950 placeholder:text-slate-400 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 disabled:bg-slate-100 disabled:text-slate-600"
                placeholder={boardDefaultPreset || 'custom…'}
                on:input={handlePresetInput}
                disabled={Boolean(activeSession)}
              />
              <datalist id="preset-options">
                {#each presetChoices as choice}
                  <option value={choice}></option>
                {/each}
              </datalist>
            </div>
          </div>

          <label class="grid gap-1 text-sm font-medium text-slate-700">
            Device name
            <input
              bind:value={serialNumber}
              name="device-name"
              autocomplete="off"
              spellcheck={false}
              class="rounded border border-slate-300 bg-white px-3 py-1.5 text-slate-950 placeholder:text-slate-400 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600"
              placeholder="Muse device name…"
            />
          </label>

          <label class="flex items-center justify-between gap-3 rounded border border-slate-200 bg-slate-50 px-3 py-2 text-sm font-medium text-slate-800">
            <span class="min-w-0">
              <span class="block">Safety cap</span>
              <span class="block text-xs font-normal text-slate-600">Off means run until Stop.</span>
            </span>
            <span class="inline-flex items-center gap-2 text-xs text-slate-600">
              <input
                bind:checked={recordingHasTimeLimit}
                type="checkbox"
                name="recording-safety-cap-enabled"
                class="size-4 rounded border-slate-300 text-blue-600 focus-visible:ring-blue-600"
              />
              Enabled
            </span>
          </label>

          {#if recordingHasTimeLimit}
            <label class="grid gap-1 text-sm font-medium text-slate-700">
              Safety cap (min)
              <input
                bind:value={recordingMinutes}
                type="number"
                name="recording-safety-cap-minutes"
                min={minRecordingMinutes}
                max={maxRecordingMinutes}
                step="0.05"
                inputmode="decimal"
                autocomplete="off"
                class="rounded border border-slate-300 bg-white px-3 py-1.5 text-slate-950 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600"
                on:blur={clampRecordingMinutes}
              />
            </label>
          {/if}

          <details class="rounded border border-slate-200 bg-slate-50 px-3 py-2" open={selectedBoardReadiness.blocking || Boolean(preflightError)}>
            <summary class="flex cursor-pointer list-none items-center justify-between gap-3 text-sm font-medium text-slate-800">
              <span class="inline-flex min-w-0 items-center gap-2">
                <ListChecks size={16} aria-hidden="true" class="text-slate-600" />
                <span class="truncate">Preflight</span>
              </span>
              <span class={cn('shrink-0 rounded border px-2 py-1 text-xs font-medium', statusClass(selectedBoardReadiness.tone))}>
                {selectedBoardReadiness.label}
              </span>
            </summary>
            <p class="mt-2 text-sm text-slate-700 text-pretty">
              {preflightSummary(preflight, selectedPreflightBoard)}
            </p>
            {#if recordingHasTimeLimit}
              <p class="mt-2 text-xs text-slate-600 tabular-nums">Cap {normalizedRecordingMinutes()}m</p>
            {/if}
            <div class="mt-2 grid grid-cols-2 gap-2 text-xs text-slate-600">
              <span class="truncate">Default {preflight?.defaultBoard ?? 'muse-s'} / {preflight?.defaultPreset ?? 'p61'}</span>
              <span class="truncate text-right">{preflight?.system ?? 'Platform'} {preflight?.macos ?? ''}</span>
              <span class="truncate">Python {preflight?.pythonVersion ?? '--'}</span>
              <span class="truncate text-right">BT {preflight?.bluetoothStatus ?? 'unknown'}</span>
            </div>

            {#if selectedPreflightBoard?.note}
              <p class="mt-2 text-xs text-slate-600 text-pretty">{selectedPreflightBoard.note}</p>
            {/if}
            <p class="mt-2 text-xs text-slate-600 text-pretty">{selectedBoardReadiness.reason}</p>
            {#if preflight?.bluetoothNote}
              <p class="mt-1 text-xs text-slate-500 text-pretty">{preflight.bluetoothNote}</p>
            {/if}
            <button type="button" class="mt-2 inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs font-semibold text-slate-700 hover:bg-slate-100 disabled:opacity-50" on:click={refreshPreflight} disabled={busyAction !== ''}>
              <RefreshCw size={12} aria-hidden="true" /> Recheck setup
            </button>
          </details>

          <details class="rounded border border-slate-200 bg-slate-50 px-3 py-2">
            <summary class="flex cursor-pointer list-none items-center gap-2 text-sm font-medium text-slate-800">
              <ShieldCheck size={16} aria-hidden="true" class="text-slate-600" />
              Data &amp; privacy
            </summary>
            <p class="mt-2 break-words font-mono text-xs leading-5 text-slate-700">{preflight?.recordingsRoot ?? 'Recording location unavailable'}</p>
            <p class="mt-2 text-xs leading-5 text-slate-600 text-pretty">Back up the entire folder before changing data locations or upgrading.</p>
          </details>

          <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <button
              type="button"
              class="inline-flex min-h-11 items-center justify-center gap-2 rounded-xl bg-blue-600 px-3 py-2 text-sm font-semibold text-white hover:bg-blue-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:bg-slate-300"
              on:click={handleStart}
              disabled={initialLoading || Boolean(bootstrapError) || selectedBoardReadiness.blocking || busyAction !== '' || Boolean(activeSession)}
            >
              <Play size={16} aria-hidden="true" />
              {isBusy('start') ? 'Starting…' : 'Start'}
            </button>

            <button
              type="button"
              class="inline-flex min-h-11 items-center justify-center gap-2 rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm font-semibold text-slate-800 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:text-slate-400"
              on:click={handleStop}
              disabled={busyAction !== '' || !activeSession}
            >
              <CircleStop size={16} aria-hidden="true" />
              {isBusy('stop') ? 'Ending…' : activeSession ? 'End night' : 'Stop'}
            </button>
          </div>
          {#if !initialLoading}
            <p
              class={cn(
                'mt-2 rounded border px-3 py-2 text-xs text-pretty',
                selectedBoardReadiness.blocking
                  ? 'border-amber-200 bg-amber-50 text-amber-900'
                  : 'border-slate-200 bg-slate-50 text-slate-700'
              )}
              role="status"
            >
              {selectedBoardReadiness.blocking ? 'Start unavailable: ' : ''}{selectedBoardReadiness.reason}
            </p>
          {/if}

          {#if recorderError}
            <p class="rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700 text-pretty" aria-live="polite">
              {recorderError}
            </p>
          {/if}
        </div>

        <dl class="mt-3 grid grid-cols-2 gap-3 border-t border-slate-200 pt-3 text-xs">
          <div>
            <dt class="text-slate-500">Active session</dt>
            <dd class="mt-1 truncate font-medium text-slate-950">{activeSession?.label ?? activeSession?.id ?? 'None'}</dd>
          </div>
          <div>
            <dt class="text-slate-500">Selected</dt>
            <dd class="mt-1 truncate font-medium text-slate-950">{selectedSession?.label ?? selectedSession?.id ?? 'None'}</dd>
          </div>
        </dl>
      </section>

      <section class={cn('rounded-2xl border border-slate-200 bg-white p-4 shadow-sm sm:p-5 lg:order-1 lg:col-span-8', activeSession ? 'order-1' : 'order-2')}>
        <div class="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div>
            <h2 class="text-balance text-lg font-semibold text-slate-950">Live EEG</h2>
            <button class="mt-2 min-h-11 rounded border border-slate-300 px-3 text-sm text-slate-700" on:click={() => quietMode = true}>Enter quiet mode</button>
            <p class="mt-0.5 text-sm text-slate-600 text-pretty">
              Four-channel live traces from TP9, AF7, AF8, and TP10.
            </p>
          </div>
          <span class="rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs font-medium text-slate-600 tabular-nums">
            {latestFrameLabel}
          </span>
        </div>

        <div class="mt-3">
          <EegCanvas {samples} connected={liveConnected} stale={!liveFresh} />
          <p class="mt-2 text-xs text-slate-500">Latest downsampled EEG window · each channel auto-scales independently; amplitudes are not comparable between channels. The durable sample count advances when data is saved and may briefly lag the live trace.</p>
          {#if activeSession && !liveFresh}
            <p class="mt-2 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900" role="status">{liveStateLabel}. The plot and signal quality do not confirm current sampling. Check recorder progress before relying on this capture.</p>
          {/if}
        </div>

        <div class="mt-3 grid grid-cols-2 gap-2 lg:grid-cols-4">
          {#each CHANNELS as channel}
            <div class="rounded-xl border border-slate-200 bg-slate-50 p-3">
              <div class="flex items-center justify-between gap-2">
                <p class="font-medium text-slate-950">{channel}</p>
                <span class={cn('size-3 rounded-full', contactClass(displayedContacts[channel].state))}></span>
              </div>
              <p class="mt-1 text-xs text-slate-500">Signal quality</p>
              <p class="text-sm font-semibold text-slate-800">{displayedContacts[channel].state}</p>
              <p class="text-xs text-slate-500 tabular-nums">
                Score {displayedContacts[channel].score ?? '--'}
              </p>
            </div>
          {/each}
        </div>
      </section>

      <section class="order-3 rounded-2xl border border-slate-200 bg-slate-950 p-4 text-white shadow-sm sm:p-5 lg:col-span-12">
        <div class="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <p class="inline-flex items-center gap-2 text-sm font-semibold text-white">
              <Clock3 size={16} aria-hidden="true" />
              Processing now
            </p>
            <p class="mt-1 text-sm text-slate-400 text-pretty">
              Recorder finalization and analysis tasks update here while you stay on the workbench.
            </p>
          </div>
          <span class="rounded-full border border-slate-700 bg-slate-900 px-3 py-1 text-xs font-semibold text-slate-300 tabular-nums">
            {activeJobs.length} active
          </span>
        </div>
        {#if activeJobs.length === 0}
          <div class="mt-4 rounded-xl border border-dashed border-slate-700 bg-slate-900/70 px-4 py-3 text-sm text-slate-400">
            No active work. Start a recording or queue analysis from Results.
          </div>
        {:else}
          <div class="mt-4 grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {#each activeJobs as job}
              <article class="rounded-xl border border-slate-700 bg-slate-900 p-4">
                <div class="flex items-start justify-between gap-3">
                  <div class="min-w-0">
                    <p class="truncate text-sm font-semibold text-white">{job.title}</p>
                    <p class="mt-1 truncate text-xs text-slate-500">{job.sessionId ?? job.id}</p>
                  </div>
                  <StatusBadge label={job.status} toneClass={statusClass(job.status)} />
                </div>
                <ProgressBar label={`${job.title} progress`} value={job.progress} />
                <p class="mt-3 text-xs leading-5 text-slate-400 text-pretty">{job.message ?? job.kind}</p>
              </article>
            {/each}
          </div>
        {/if}
      </section>

    </div>
    {:else}
    <div id="panel-archive" role="tabpanel" aria-labelledby="tab-archive" tabindex="0" class="grid min-w-0 gap-5">
      <section class="min-w-0 rounded-2xl border border-slate-200 bg-white p-4 shadow-sm sm:p-5">
        <ArchiveNavigator nights={orderedNights} bind:selectedId={selectedReportNightId} />
      </section>
      {#if selectedLogicalSession}
        <section class="rounded-2xl border border-blue-200 bg-blue-50 p-4 shadow-sm sm:p-5" aria-labelledby="selected-night-results-title">
          <div class="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
            <div class="min-w-0"><p class="text-xs font-semibold uppercase tracking-[0.14em] text-blue-700">Selected night</p><h2 id="selected-night-results-title" class="mt-1 truncate text-xl font-semibold text-slate-950">{selectedLogicalSession.label ?? formatDate(selectedLogicalSession.startedAt)}</h2><p class="mt-1 text-sm text-slate-700">{formatDate(selectedLogicalSession.startedAt)} → {formatDate(selectedLogicalSession.stoppedAt)} · {selectedLogicalSession.partCount} parts · {partFailureSummary(selectedLogicalSession)}</p></div>
            {#if selectedReportUrl}<a href={selectedReportUrl} target="_blank" rel="noreferrer" class="inline-flex min-h-10 shrink-0 items-center justify-center rounded-xl bg-blue-700 px-3 py-2 text-sm font-semibold text-white hover:bg-blue-800">Open full-night report</a>{/if}
          </div>
          <div class="mt-4 grid grid-cols-2 gap-2 sm:grid-cols-4"><div class="rounded-lg border border-blue-200 bg-white px-3 py-2"><span class="block text-xs text-slate-500">Captured</span><strong class="text-sm text-slate-950">{formatDuration(selectedLogicalSession.recordedDurationSeconds ?? selectedLogicalSession.durationSeconds)}</strong></div><div class="rounded-lg border border-blue-200 bg-white px-3 py-2"><span class="block text-xs text-slate-500">Coverage</span><strong class="text-sm text-slate-950">{selectedLogicalSession.coverageFraction === null ? 'Unknown' : `${Math.round(selectedLogicalSession.coverageFraction * 100)}%`}</strong></div><div class="rounded-lg border border-blue-200 bg-white px-3 py-2"><span class="block text-xs text-slate-500">Status</span><strong class="text-sm text-slate-950">{statusLabel(selectedLogicalSession.status)}</strong></div><div class="rounded-lg border border-blue-200 bg-white px-3 py-2"><span class="block text-xs text-slate-500">Analysis</span><strong class="text-sm text-slate-950">{selectedNightActiveAnalysisJobs.length > 0 ? 'Running' : selectedStageValidation === 'user_disputed' ? 'Unreliable stages' : selectedAnalysisRevision !== '0' ? 'Ready' : 'Not run'}</strong></div></div>
          {#if selectedStageValidation === 'user_disputed'}<div class="mt-4 rounded-xl border border-red-300 bg-red-50 px-3 py-3 text-sm text-red-950" role="alert"><p class="font-semibold">Sleep staging unreliable</p><p class="mt-1">This night’s stage interpretation was marked for user review. Treat the displayed stage estimates as unreliable; the underlying predictions and captured EEG remain available for inspection.</p></div>{/if}
        </section>
        <section class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm sm:p-5" aria-labelledby="inline-report-title">
          <div class="flex flex-wrap items-center justify-between gap-3"><div><h2 id="inline-report-title" class="text-lg font-semibold text-slate-950">Full-night report</h2><p class="mt-1 text-sm text-slate-600">Saved report for the selected night, with capture gaps preserved.</p></div>{#if selectedReportUrl}<a href={selectedReportUrl} target="_blank" rel="noreferrer" class="text-sm font-semibold text-blue-700 hover:text-blue-900">Open in new tab</a>{/if}</div>
          {#if selectedNightActiveAnalysisJobs.length > 0}<p class="mt-3 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900">Analysis is still running; the report will update when the night job completes.</p>{/if}
          {#if selectedReportUrl}
            {#if reportLoadState === 'error'}
              <div class="mt-3 flex flex-wrap items-center justify-between gap-2 rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700" role="alert">
                <span>Report unavailable: {reportLoadError}</span>
                <button
                  type="button"
                  class="inline-flex min-h-9 items-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 font-medium text-slate-800 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600"
                  on:click={retryReport}
                >
                  <RefreshCw size={13} aria-hidden="true" />
                  Retry
                </button>
              </div>
            {:else}
              {#if reportLoadState === 'loading'}<p class="mt-3 text-sm text-slate-600" role="status">Loading report…</p>{/if}
              {#key reportRequestKey}<iframe use:reportFrameAutoHeight title="Selected night full report" src={reportFrameUrl} class="mt-3 block w-full rounded-xl border border-slate-200 bg-white" scrolling="no" on:load={handleReportLoad}></iframe>{/key}
            {/if}
          {:else}<p class="mt-3 text-sm text-slate-600">No saved report is available yet.</p>{/if}
        </section>
      {/if}
      <NightComparison nights={orderedNights} />
      <details class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
        <summary class="cursor-pointer list-none text-sm font-semibold text-slate-950">Combine nights <span class="ml-2 text-xs font-normal text-slate-500">Advanced recovery action</span></summary>
        <section class="mt-3">
        <div class="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
          <div>
            <h2 class="text-base font-semibold text-slate-950">Combine nights</h2>
            <p class="mt-1 text-sm text-slate-600">Join compatible stopped nights when a restart created separate logical captures.</p>
          </div>
          <div class="flex w-full flex-col gap-2 sm:w-auto sm:flex-row">
            <select bind:value={selectedMergeNightId} class="min-h-10 rounded border border-slate-300 px-3 text-sm" aria-label="Night to combine">
              <option value="">Choose a compatible night</option>
              {#each mergeCandidates as night}
                <option value={night.id}>{formatSessionOption(night)}</option>
              {/each}
            </select>
            <button type="button" class="inline-flex min-h-10 items-center justify-center rounded-xl bg-slate-900 px-3 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:cursor-not-allowed disabled:bg-slate-300" on:click={handleMergeNight} disabled={!selectedMergeNightId || busyAction !== ''}>
              {isBusy('merge') ? 'Combining…' : 'Combine nights'}
            </button>
          </div>
        </div>
        </section>
      </details>
      <section class="min-w-0 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
        <div class="grid gap-4 lg:grid-cols-[minmax(0,1fr)_auto] lg:items-end">
          <div class="min-w-0">
            <h2 class="text-balance text-lg font-semibold text-slate-950">Analysis</h2>
            <p class="mt-1 text-sm text-slate-600 text-pretty">
              Scope: selected night. One sequential analysis job covers every durable EEG part, including failed parts with recoverable samples; disconnect gaps remain no-data.
            </p>
            <p class="mt-2 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900 text-pretty">
              Research-only analysis: these labels and probabilities are not clinical diagnoses, validated AI staging, or a replacement for polysomnography. Review waveform quality and flagged epochs.
            </p>
            <p class="mt-1 truncate text-xs font-medium text-slate-500">
              {analysisScopeSummary(selectedLogicalSession, selectedLogicalJobs, selectedNightAnalyzableParts)}
            </p>
          </div>
          <button
              type="button"
              class="inline-flex min-h-11 items-center justify-center gap-2 self-end rounded-xl bg-blue-600 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:bg-slate-300"
              on:click={handleAnalyze}
              disabled={busyAction !== '' || !selectedLogicalSession || selectedNightAnalyzableParts.length === 0 || selectedNightActiveAnalysisJobs.length > 0}
            >
              <BrainCircuit size={16} aria-hidden="true" />
              {analysisButtonText}
          </button>
        </div>
        {#if analysisError}
          <p class="mt-3 rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700 text-pretty" aria-live="polite">
            {analysisError}
          </p>
        {/if}
      </section>

      <details class="rounded-xl border border-slate-200 bg-white p-4">
        <summary class="cursor-pointer list-none text-sm font-semibold text-slate-950">Epoch review <span class="ml-2 text-xs font-normal text-slate-500">Inspect stage estimates and waveform evidence for the selected night</span></summary>
        <EpochReview nightId={selectedLogicalSession && !['starting', 'recording', 'stopping', 'assembling'].includes(selectedLogicalSession.status) ? selectedLogicalSession.id : ''} nightLabel={selectedLogicalSession?.label ?? ''} bind:drafts={reviewDrafts} />
      </details>

    <div class="grid min-w-0 grid-cols-1 gap-5 xl:grid-cols-12">
      <section class="order-2 min-w-0 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm xl:order-1 xl:col-span-8">
        <div class="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 class="text-balance text-lg font-semibold text-slate-950">Nights, parts & jobs</h2>
            <p class="mt-1 text-sm text-slate-600 text-pretty">Browse logical sleep nights, then inspect recorder parts and analysis jobs for the selected night.</p>
          </div>
          <div class="inline-flex rounded-xl border border-slate-300 bg-white p-1" role="tablist" aria-label="Session browser">
            <button
              type="button"
              id="tab-nights"
              role="tab"
              aria-selected={browserTab === 'sessions'}
              aria-controls="panel-nights"
              tabindex={browserTab === 'sessions' ? 0 : -1}
              class={cn(
                'min-h-11 rounded-lg px-3 py-2 text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600',
                browserTab === 'sessions' ? 'bg-slate-950 text-white' : 'text-slate-700 hover:bg-slate-100'
              )}
              on:keydown={(event) => handleTabKeydown(event, browserTabOptions, browserTab, (value) => (browserTab = value as BrowserTab))}
              on:click={() => (browserTab = 'sessions')}
            >
              Nights
            </button>
            <button
              type="button"
              id="tab-parts-jobs"
              role="tab"
              aria-selected={browserTab === 'runs'}
              aria-controls="panel-parts-jobs"
              tabindex={browserTab === 'runs' ? 0 : -1}
              class={cn(
                'min-h-11 rounded-lg px-3 py-2 text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600',
                browserTab === 'runs' ? 'bg-slate-950 text-white' : 'text-slate-700 hover:bg-slate-100'
              )}
              on:keydown={(event) => handleTabKeydown(event, browserTabOptions, browserTab, (value) => (browserTab = value as BrowserTab))}
              on:click={() => (browserTab = 'runs')}
            >
              Parts & jobs
            </button>
          </div>
        </div>

        {#if browserTab === 'sessions'}
          <div id="panel-nights" role="tabpanel" aria-labelledby="tab-nights" tabindex="0" class="mt-4">
            <p class="text-sm text-slate-600">Choose a night in Results above. Open Parts &amp; jobs only when you need part-level evidence.</p>
          </div>
        {:else}
          <div id="panel-parts-jobs" role="tabpanel" aria-labelledby="tab-parts-jobs" tabindex="0" class="mt-4 min-w-0">
            <div class="mb-3 flex items-center justify-between gap-3">
              <p class="truncate text-sm font-medium text-slate-800">
                {selectedLogicalSession?.label ?? selectedLogicalSession?.id ?? 'No night selected'}
              </p>
              <span class="text-xs text-slate-500 tabular-nums">{selectedLogicalJobs.length} jobs</span>
            </div>

            <div class="grid min-w-0 gap-3 md:grid-cols-2">
              {#if !selectedLogicalSession}
                <EmptyState className="md:col-span-2" title="No night selected." message="Choose a night above to see its acquisition and analysis jobs." />
              {:else}
                <article class="min-w-0 rounded border border-slate-200 bg-white p-4 md:col-span-2">
                  <details>
                    <summary class="flex cursor-pointer list-none items-center justify-between gap-3 text-sm font-semibold text-slate-950"><span>Acquisition parts</span><span class="text-xs font-normal text-slate-500">{selectedLogicalSession.partCount} parts · open for details</span></summary>
                    <div class="mt-3">
                  <div class="mt-3 grid min-w-0 gap-2 md:grid-cols-2">
                    {#each selectedLogicalParts as part, index}
                      <div class={cn('min-w-0 rounded border bg-slate-50 p-3', selectedAcquisitionPart?.id === part.id ? 'border-blue-500 ring-2 ring-blue-100' : 'border-slate-200')}>
                        <div class="flex items-center justify-between gap-2">
                          <p class="truncate text-xs font-medium text-slate-700">Part {index + 1}</p>
                          <StatusBadge label={statusLabel(part.status)} toneClass={statusClass(part.status)} className="py-0.5" />
                        </div>
                        <p class="mt-1 truncate text-xs text-slate-500">{part.id}</p>
                        <p class="mt-1 text-xs text-slate-600 tabular-nums">
                          {formatDuration(part.recordedDurationSeconds ?? part.durationSeconds)}
                        </p>
                        {#if acquisitionEvidenceSummary(part.recordingProgress)}
                          <p class="mt-2 rounded border border-blue-100 bg-blue-50 px-2 py-1 text-xs text-blue-800 text-pretty">
                            {acquisitionEvidenceSummary(part.recordingProgress)}
                          </p>
                        {/if}
                        {#if part.restartEvent}
                          <p class="mt-2 rounded border border-amber-200 bg-amber-50 px-2 py-1 text-xs text-amber-800 text-pretty">
                            {restartSummary(part.restartEvent)}
                          </p>
                        {/if}
                        <div class="mt-3 flex flex-wrap gap-2">
                          <button
                            type="button"
                            class="inline-flex items-center justify-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 disabled:cursor-not-allowed disabled:opacity-50"
                            on:click={() => (selectedSessionId = part.id)}
                            aria-pressed={selectedAcquisitionPart?.id === part.id}
                          >
                            <ListChecks size={14} aria-hidden="true" />
                            Select
                          </button>
                          <button
                            type="button"
                            class="inline-flex items-center justify-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 disabled:cursor-not-allowed disabled:opacity-50"
                            on:click={() => handleAnalyzeSession(part)}
                            disabled={busyAction !== '' || jobsForSession(part.id, jobs).some((job) => job.kind.toLowerCase() === 'analysis' && isActiveJobStatus(job.status))}
                          >
                            <BrainCircuit size={14} aria-hidden="true" />
                            Analyze
                          </button>
                        </div>
                      </div>
                    {/each}
                    {#if selectedLogicalSession.partCount > selectedLogicalParts.length}
                      <div class="rounded border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800 md:col-span-2">
                        Showing {selectedLogicalParts.length} of {selectedLogicalSession.partCount} parts. Refresh the session catalog if part details are still loading.
                      </div>
                    {/if}
                  </div>

                  <section class="mt-4 min-w-0 rounded border border-slate-200 bg-white p-3" aria-labelledby="selected-artifacts-heading">
                    <div class="flex min-w-0 flex-wrap items-center justify-between gap-2">
                      <div class="min-w-0">
                        <h4 id="selected-artifacts-heading" class="text-sm font-semibold text-slate-950">Artifacts</h4>
                        <p class="mt-1 truncate text-xs text-slate-500">Selected part: {selectedAcquisitionPart?.id ?? 'None'}</p>
                      </div>
                      {#if selectedAcquisitionPart}
                        <button type="button" class="inline-flex min-h-9 items-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600" on:click={retrySelectedPartDetail} aria-label="Refresh selected part artifacts">
                          <RefreshCw size={13} aria-hidden="true" /> Refresh
                        </button>
                      {/if}
                    </div>
                    {#if selectedPartDetail?.repairAvailable && selectedAcquisitionPart}
                      <div class="mt-3 flex flex-wrap items-center justify-between gap-3 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900" role="status" aria-live="polite">
                        <div>
                          <p class="font-medium">Artifacts can be recovered</p>
                          <p class="mt-0.5 text-xs text-amber-800">Rebuild final artifacts from this part’s durable capture segments.</p>
                        </div>
                        <button
                          type="button"
                          class="inline-flex min-h-9 items-center gap-1 rounded border border-amber-300 bg-white px-2 py-1 text-xs font-semibold text-amber-900 hover:bg-amber-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-amber-600 disabled:cursor-not-allowed disabled:opacity-60"
                          on:click={handleRepairSelectedPart}
                          disabled={busyAction !== '' || selectedPartRecoveryJobActive}
                        >
                          <RefreshCw size={13} aria-hidden="true" />
                          {busyAction === 'repair' || selectedPartRecoveryJobActive ? 'Recovering…' : 'Recover artifacts'}
                        </button>
                      </div>
                    {/if}
                    {#if repairError}
                      <p class="mt-3 rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700" role="alert">Recovery unavailable: {repairError}</p>
                    {/if}
                    {#if selectedPartDetailLoadingId}
                      <p class="mt-3 rounded border border-blue-100 bg-blue-50 px-3 py-2 text-sm text-blue-800" role="status" aria-live="polite">Loading artifacts…</p>
                    {:else if selectedPartDetailError}
                      <div class="mt-3 flex flex-wrap items-center justify-between gap-2 rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700" role="alert">
                        <span>Artifacts unavailable: {selectedPartDetailError}</span>
                        <button type="button" class="inline-flex min-h-9 items-center gap-1 rounded border border-red-300 bg-white px-2 py-1 font-medium text-red-800 hover:bg-red-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-red-600" on:click={retrySelectedPartDetail}><RefreshCw size={13} aria-hidden="true" /> Retry</button>
                      </div>
                    {:else if !selectedPartDetail}
                      <p class="mt-3 text-sm text-slate-600">Select an acquisition part to inspect its registered files.</p>
                    {:else if selectedPartDetail.artifacts.length === 0}
                      <p class="mt-3 rounded border border-dashed border-slate-300 px-3 py-2 text-sm text-slate-600">No registered artifacts for this part.</p>
                    {:else}
                      {@const groups = ['Capture', 'Metadata & quality', 'Analysis & diagnostics']}
                      {#each groups as group}
                        {@const items = selectedPartDetail.artifacts.filter((artifact) => artifactGroup(artifact.kind) === group)}
                        {#if items.length > 0}
                          {#if group === 'Analysis & diagnostics'}
                            <details class="mt-3 rounded border border-slate-200 bg-slate-50 p-2">
                              <summary class="cursor-pointer px-1 text-sm font-semibold text-slate-800">{group} ({items.length})</summary>
                              <div class="mt-2 grid min-w-0 gap-2">{#each items as artifact}
                                <div class="min-w-0 rounded border border-slate-200 bg-white p-2">
                                  <div class="flex min-w-0 flex-wrap items-start justify-between gap-2"><div class="min-w-0"><p class="break-words text-sm font-medium text-slate-900">{artifact.filename}</p><p class="mt-1 break-words text-xs text-slate-500">{artifactLabel(artifact.kind)} · <span class="font-mono">{artifact.kind}</span></p>{#if artifact.relativePath && artifact.relativePath !== artifact.filename}<p class="mt-1 break-all font-mono text-xs text-slate-500">{artifact.relativePath}</p>{/if}</div>{#if artifact.downloadUrl && artifact.available}<a class="inline-flex min-h-9 shrink-0 items-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600" href={artifact.downloadUrl} download aria-label={`Download ${artifact.filename}`}><Download size={13} aria-hidden="true" /> Download</a>{:else}<StatusBadge label="Unavailable" toneClass="border-slate-200 bg-slate-100 text-slate-600" className="py-0.5" />{/if}</div>
                                  <p class="mt-1 break-words text-xs text-slate-500">{artifact.mimeType ?? 'Unknown type'} · {formatBytes(artifact.sizeBytes)} · Registered {formatDate(artifact.registeredAt)} · Modified {formatDate(artifact.modifiedAt)}</p>
                                </div>
                              {/each}</div>
                            </details>
                          {:else}
                            <div class="mt-3"><h5 class="text-xs font-semibold uppercase tracking-wide text-slate-500">{group} ({items.length})</h5><div class="mt-2 grid min-w-0 gap-2">{#each items as artifact}
                              <div class="min-w-0 rounded border border-slate-200 bg-white p-2"><div class="flex min-w-0 flex-wrap items-start justify-between gap-2"><div class="min-w-0"><p class="break-words text-sm font-medium text-slate-900">{artifact.filename}</p><p class="mt-1 break-words text-xs text-slate-500">{artifactLabel(artifact.kind)} · <span class="font-mono">{artifact.kind}</span></p>{#if artifact.relativePath && artifact.relativePath !== artifact.filename}<p class="mt-1 break-all font-mono text-xs text-slate-500">{artifact.relativePath}</p>{/if}</div>{#if artifact.downloadUrl && artifact.available}<a class="inline-flex min-h-9 shrink-0 items-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600" href={artifact.downloadUrl} download aria-label={`Download ${artifact.filename}`}><Download size={13} aria-hidden="true" /> Download</a>{:else}<StatusBadge label="Unavailable" toneClass="border-slate-200 bg-slate-100 text-slate-600" className="py-0.5" />{/if}</div><p class="mt-1 break-words text-xs text-slate-500">{artifact.mimeType ?? 'Unknown type'} · {formatBytes(artifact.sizeBytes)} · Registered {formatDate(artifact.registeredAt)} · Modified {formatDate(artifact.modifiedAt)}</p></div>
                            {/each}</div></div>
                          {/if}
                        {/if}
                      {/each}
                    {/if}
                  </section>
                    </div>
                  </details>
                </article>

                {#if selectedLogicalJobs.length === 0}
                  <EmptyState className="md:col-span-2" title="No jobs for this night." message="Analyze a recorded part from this pane to create analysis jobs." />
                {:else}
                  {#each selectedLogicalJobs as job}
                    <article class="min-w-0 rounded border border-slate-200 bg-slate-50 p-4">
                      <div class="flex items-center justify-between gap-3">
                        <div class="min-w-0">
                          <h3 class="truncate text-sm font-semibold text-slate-950">{job.title}</h3>
                          <p class="mt-1 truncate text-xs text-slate-500">{job.id}</p>
                        </div>
                        <StatusBadge label={statusLabel(job.status)} toneClass={statusClass(job.status)} />
                      </div>

                      <ProgressBar label={`${job.title} progress`} value={job.progress} />

                      <div class="mt-3 grid grid-cols-2 gap-2 text-xs text-slate-600">
                        <span class="truncate">Lane {job.lane}</span>
                        <span class="text-right tabular-nums">{progressLabel(job.progress)}</span>
                        <span class="truncate">{job.kind}</span>
                        <span class="truncate text-right">{formatDate(job.updatedAt)}</span>
                      </div>

                      <p class="mt-3 text-sm text-slate-700 text-pretty">{job.message ?? job.kind}</p>

                      {#if job.kind.toLowerCase() === 'recording' && acquisitionEvidenceSummary(job.recordingProgress)}
                        <p class="mt-2 rounded border border-blue-100 bg-blue-50 px-2 py-1 text-xs text-blue-800 text-pretty">
                          {acquisitionEvidenceSummary(job.recordingProgress)}
                        </p>
                      {/if}

                      {#if job.recordingRestart}
                        <p class="mt-2 rounded border border-amber-200 bg-amber-50 px-2 py-1 text-xs text-amber-800 text-pretty">
                          {jobRestartSummary(job)}
                        </p>
                      {/if}

                      {#if job.error}
                        <p class="mt-2 rounded border border-red-200 bg-red-50 px-2 py-1 text-xs text-red-700 text-pretty">
                          {job.error}
                        </p>
                      {/if}
                    </article>
                  {/each}
                {/if}
              {/if}
            </div>
          </div>
        {/if}
      </section>

      <section class="order-1 min-w-0 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm xl:order-2 xl:col-span-4">
        <div class="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 class="text-balance text-lg font-semibold text-slate-950">Active jobs</h2>
            <p class="mt-1 text-sm text-slate-600 text-pretty">Recording and analysis work currently visible to the app.</p>
          </div>
          <span class="rounded border border-slate-200 bg-slate-50 px-2 py-1 text-xs font-medium text-slate-600 tabular-nums">
            {activeJobs.length} jobs
          </span>
        </div>

        <div class="mt-4 grid gap-3">
          {#if activeJobs.length === 0}
            <EmptyState title="No active recording or analysis jobs." message="Start a recording from Workbench or analyze a selected night in Results." />
          {:else}
            {#each activeJobs as job}
              <article class="min-w-0 rounded border border-slate-200 bg-slate-50 p-4">
                <div class="flex items-center justify-between gap-3">
                  <div class="min-w-0">
                    <h3 class="truncate text-sm font-semibold text-slate-950">{job.title}</h3>
                    <p class="mt-1 truncate text-xs text-slate-500">{job.id}</p>
                  </div>
                  <StatusBadge label={job.status} toneClass={statusClass(job.status)} />
                </div>

                <ProgressBar label={`${job.title} progress`} value={job.progress} />

                <div class="mt-3 grid grid-cols-2 gap-2 text-xs text-slate-600">
                  <span class="truncate">Session {job.sessionId ?? 'unknown'}</span>
                  <span class="text-right tabular-nums">{progressLabel(job.progress)}</span>
                  <span class="truncate">Lane {job.lane}</span>
                  <span class="truncate text-right">{formatDate(job.updatedAt)}</span>
                </div>

                <p class="mt-3 text-sm text-slate-700 text-pretty">{job.message ?? job.kind}</p>

                {#if job.kind.toLowerCase() === 'recording' && acquisitionEvidenceSummary(job.recordingProgress)}
                  <p class="mt-2 rounded border border-blue-100 bg-blue-50 px-2 py-1 text-xs text-blue-800 text-pretty">
                    {acquisitionEvidenceSummary(job.recordingProgress)}
                  </p>
                {/if}

                {#if job.recordingRestart}
                  <p class="mt-2 rounded border border-amber-200 bg-amber-50 px-2 py-1 text-xs text-amber-800 text-pretty">
                    {jobRestartSummary(job)}
                  </p>
                {/if}

                {#if job.error}
                  <p class="mt-2 rounded border border-red-200 bg-red-50 px-2 py-1 text-xs text-red-700 text-pretty">
                    {job.error}
                  </p>
                {/if}
              </article>
            {/each}
          {/if}
        </div>
      </section>
    </div>
    </div>
    {/if}
    </div>
  </div>
  {/if}
</main>
