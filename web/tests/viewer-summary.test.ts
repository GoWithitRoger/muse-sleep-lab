import assert from 'node:assert/strict';
import test from 'node:test';
import { longestSleepStretch, moonPhase, parseImport, rowMinutes, trustLevel, type ResultsSummary, type Stage } from '../src/viewer/summary.ts';

function makeSummary(overrides: Record<string, unknown> = {}, stages?: Stage[]): ResultsSummary {
  const grid: Stage[] = stages ?? [...Array(100).fill('N2'), ...Array(20).fill('W')];
  const base = {
    schema_version: 2,
    summary_type: 'sleep_results_summary',
    generated_at: '2026-10-29T00:00:00Z',
    night: { id: 'n1', started_at: '2026-10-28T23:00:00Z', stopped_at: null, part_count: 1, synthetic: false },
    scorer: { id: 'yasa_baseline', version: '1', status: 'done', eeg_derivation: 'AF8-TP9', eog_derivation: null, reference: null },
    metrics: { time_in_bed_min: 100, recorded_min: 100, not_recorded_min: 0, stage_minutes: {}, stage_latency_min: {} },
    hypnogram: { epoch_s: 30, stages: grid, confidence: grid.map(() => 0.9) },
    confidence: { mean: 0.9, low_confidence_epochs: 0, low_confidence_threshold: 0.5, uncertain_gap_epochs: 0 },
    signal_quality: { unscored_fraction: 0, channels: [] },
    synthetic_reference: null,
    validation: null,
    caveats: []
  };
  return { ...base, ...overrides } as unknown as ResultsSummary;
}

test('parseImport accepts a v2 snapshot and rejects v1 with re-export guidance', () => {
  const snapshot = { snapshot_type: 'sleep_results_snapshot', summaries: [makeSummary()] };
  assert.equal(parseImport(snapshot).length, 1);
  const old = { snapshot_type: 'sleep_results_snapshot', summaries: [makeSummary({ schema_version: 1 })] };
  assert.throws(() => parseImport(old), /re-export from the Lab Center/);
});

test('parseImport rejects malformed nights that would break rendering once stored', () => {
  // Imported files are untrusted and persist in IndexedDB, so a bad night
  // must be refused up front rather than crash every later launch.
  const reject = (summary: unknown) =>
    assert.throws(() => parseImport({ snapshot_type: 'sleep_results_snapshot', summaries: [summary] }), /malformed night/);
  reject({ summary_type: 'sleep_results_summary', schema_version: 2, night: { id: 'x' } });
  reject(makeSummary({ night: { id: { nested: true }, started_at: null } }));
  reject(makeSummary({ night: { id: 'n1', started_at: 'not a date' } }));
  reject(makeSummary({ hypnogram: { epoch_s: 30, stages: Array(5_000_000).fill('W'), confidence: [] } }));
  reject(makeSummary({ hypnogram: { epoch_s: 30, stages: ['W', 'BOGUS'], confidence: [null, null] } }));
  reject(makeSummary({ hypnogram: { epoch_s: 30, stages: ['W', 'N2'], confidence: [0.9] } }));
  reject(makeSummary({ caveats: [42] }));
  reject(makeSummary({ validation: 'user_disputed' }));
  reject(makeSummary({ validation: { status: 3, reason: null } }));
  assert.equal(moonPhase('not a date'), null);
});

test('rowMinutes counts only staged slots', () => {
  const summary = makeSummary({}, ['W', 'N2', '?', '-', '-', 'REM']);
  const minutes = rowMinutes(summary, 'clinical');
  assert.equal(minutes.reduce((sum, item) => sum + item.minutes, 0), 1.5);
  assert.equal(minutes.find((item) => item.row.key === 'N2')?.minutes, 0.5);
});

test('trustLevel is forced low when the user disputed the night', () => {
  assert.equal(trustLevel(makeSummary({ validation: { status: 'user_disputed', reason: 'awake' } })), 'low');
  assert.equal(trustLevel(makeSummary({ validation: { status: 'confirmed', reason: null } })), 'ok');
});

test('trustLevel is driven by unscored, low confidence and missing time', () => {
  assert.equal(trustLevel(makeSummary()), 'ok');

  assert.equal(trustLevel(makeSummary({ signal_quality: { unscored_fraction: 0.35, channels: [] } })), 'low');
  assert.equal(trustLevel(makeSummary({ signal_quality: { unscored_fraction: 0.15, channels: [] } })), 'review');

  const lowConf = (count: number) => ({
    confidence: { mean: 0.5, low_confidence_epochs: count, low_confidence_threshold: 0.5, uncertain_gap_epochs: 0 }
  });
  assert.equal(trustLevel(makeSummary(lowConf(60))), 'low');
  assert.equal(trustLevel(makeSummary(lowConf(30))), 'review');

  const missing = (minutes: number) => ({
    metrics: { time_in_bed_min: 100, recorded_min: 100 - minutes, not_recorded_min: minutes }
  });
  assert.equal(trustLevel(makeSummary(missing(30))), 'low');
  assert.equal(trustLevel(makeSummary(missing(15))), 'review');
});

test('moonPhase names known 2024 phases within a day', () => {
  const day = 86_400_000;
  const nameOn = (iso: string, offset: number) => moonPhase(new Date(Date.parse(iso) + offset * day).toISOString())?.name;
  for (const offset of [-1, 0, 1]) {
    assert.equal(nameOn('2024-01-11T12:00:00Z', offset), 'New Moon');
    assert.equal(nameOn('2024-01-25T12:00:00Z', offset), 'Full Moon');
    assert.equal(nameOn('2024-01-18T12:00:00Z', offset), 'First Quarter');
  }
  const full = moonPhase('2024-01-25T18:00:00Z')!;
  assert.ok(full.illumination > 0.98);
  assert.ok(moonPhase('2024-01-11T12:00:00Z')!.illumination < 0.02);
});

test('longestSleepStretch is broken by W, ? and -, and null when nothing sleeps', () => {
  const stretch = longestSleepStretch(makeSummary({}, ['N1', 'N2', 'W', 'N2', 'REM', 'N3', '?', 'N2', '-', 'N2']));
  assert.deepEqual(stretch, { minutes: 1.5, startOffsetS: 90 });
  assert.equal(longestSleepStretch(makeSummary({}, ['W', 'W', '?', '-', 'W'])), null);
  assert.equal(longestSleepStretch(makeSummary({}, [])), null);
});
