import assert from 'node:assert/strict';
import test from 'node:test';
import { normalizeLiveFrame } from '../src/lib/types.ts';
import { hasLiveSamples, liveStateLabel } from '../src/lib/live-state.ts';

test('live snapshots are evidence before and between durable segment drains', () => {
  for (const sampleCount of [0, 0, 256, 256]) {
    const frame = normalizeLiveFrame({ type: 'live', sample_count: sampleCount, eeg: { AF7: [1, 2] } });
    assert.equal(hasLiveSamples(frame!.samples), true);
  }
  assert.equal(hasLiveSamples({ AF7: [] }), false);
});

test('recorder aliases produce one waveform, with server freshness timestamp', () => {
  const eeg = { AF7: [1, 2, 3] };
  const frame = normalizeLiveFrame({ type: 'live', eeg, samples: eeg, at: '2026-09-08T00:00:00Z' });
  assert.deepEqual(frame?.samples.AF7, [1, 2, 3]);
  assert.equal(frame?.timestamp, '2026-09-08T00:00:00Z');
});

test('socket greetings and lifecycle messages are not EEG evidence', () => {
  assert.equal(normalizeLiveFrame({ type: 'hello', status: 'idle' }), null);
  assert.equal(normalizeLiveFrame({ type: 'recording_status', status: 'recording' }), null);
  assert.equal(normalizeLiveFrame('not json'), null);
});

test('row-based samples remain supported without duplicate ingestion', () => {
  const frame = normalizeLiveFrame({ samples: [[1, 2], [3, 4]], channel_order: ['AF7', 'AF8'] });
  assert.deepEqual(frame?.samples.AF7, [1, 3]);
  assert.deepEqual(frame?.samples.AF8, [2, 4]);
});

test('live labels distinguish evidence age, lifecycle and socket connectivity', () => {
  assert.equal(liveStateLabel('recording', true, null, 20000), 'Waiting for EEG');
  assert.equal(liveStateLabel('recording', true, 19000, 20000), 'Sampling');
  assert.equal(liveStateLabel('recording', true, 5000, 20000), 'EEG delayed');
  assert.equal(liveStateLabel('recording', false, 19000, 20000), 'Reconnecting');
  assert.equal(liveStateLabel('assembling', true, 5000, 20000), 'Saving artifacts');
  assert.equal(liveStateLabel('stopping', true, 19000, 20000), 'Stopping');
  assert.equal(liveStateLabel(null, true, 19000, 20000), 'Standing by');
});
