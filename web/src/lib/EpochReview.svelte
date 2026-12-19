<script lang="ts">
  import { fetchEpochReview, saveReviewNote } from './api';
  import type { EpochReview, ReviewNotes } from './review-types';
  export let nightId = '';
  export let nightLabel = '';
  export let drafts: Record<string, string> = {};
  let epoch = 0;
  let channel = 'AF7';
  let loadedNight = '';
  let review: EpochReview | null = null;
  let notes: ReviewNotes = {revision: 0, entries: []};
  let text = '';
  let savedText = '';
  let busy = false;
  let error = '';
  let notice = '';
  let request = 0;
  $: dirty = text !== savedText;
  $: selectedNotes = notes.entries.filter((entry) => entry.epoch_index === epoch);
  $: nextFlagged = review?.flagged_indices.find((index) => index > epoch);
  $: points = waveformPoints(review?.waveform.samples ?? []);
  $: if (nightId !== loadedNight) {
    loadedNight = nightId;
    epoch = 0;
    review = null;
    text = savedText = '';
    void load();
  }
  function waveformPoints(samples: number[]) {
    if (samples.length < 2) return '';
    const min = Math.min(...samples), max = Math.max(...samples);
    const span = Math.max(max - min, 0.001);
    return samples.map((value, index) => `${index / (samples.length - 1) * 1000},${110 - (value - min) / span * 100}`).join(' ');
  }
  async function load() {
    const current = ++request;
    const target = nightId;
    error = ''; notice = '';
    review = null;
    if (!target) { busy = false; return; }
    busy = true;
    try {
      const data = await fetchEpochReview(target, epoch, channel);
      if (current !== request || target !== nightId) return;
      review = data.review;
      notes = data.annotations;
      savedText = notes.entries.filter((entry) => entry.epoch_index === epoch).at(-1)?.text ?? '';
      text = drafts[`${nightId}:${epoch}`] ?? savedText;
    } catch (cause) {
      if (current === request) error = cause instanceof Error ? cause.message : String(cause);
    } finally { if (current === request) busy = false; }
  }
  function move(next: number) {
    if (dirty || busy || next < 0 || next >= (review?.epoch_count ?? 1)) return;
    epoch = next;
    void load();
  }
  async function save() {
    if (!nightId || busy) return;
    const target = nightId;
    const current = request;
    busy = true; error = ''; notice = '';
    try {
      const result = await saveReviewNote(target, epoch, notes.revision, text);
      if (current !== request || target !== nightId) return;
      notes = result.annotations;
      text = savedText = text.trim();
      delete drafts[`${nightId}:${epoch}`];
      notice = 'Observation saved locally. Previous revisions are retained.';
    } catch (cause) {
      if (current === request) {
        const message = cause instanceof Error ? cause.message : String(cause);
        if (message.startsWith('409')) {
          drafts[`${nightId}:${epoch}`] = text;
          await load();
          notice = 'Another view changed this note. Your draft is retained; review the history before saving against the current revision.';
        } else error = message;
      }
    } finally { if (current === request) busy = false; }
  }
</script>

<section class="min-w-0 rounded-xl border border-slate-200 bg-white p-4" aria-labelledby="epoch-review-title">
  <h2 id="epoch-review-title" class="text-lg font-semibold">Epoch evidence review</h2>
  <p class="mt-1 text-sm text-slate-600">{nightLabel || nightId || 'Choose an analyzed night.'} · Epochs come from the whole-night stage estimates; the trace is read from the recording part that covers each epoch.</p>
  <p class="mt-2 text-xs text-amber-800">Research estimates and personal observations, not clinical truth. Stage confidence is the model's own report and is not calibrated.</p>
  {#if nightId}
    <div class="mt-4 flex flex-wrap items-end gap-2">
      <label class="text-sm">EEG channel
        <select bind:value={channel} disabled={busy || dirty} on:change={load} class="mt-1 rounded border border-slate-300 px-3 py-2">
          <option>AF7</option><option>AF8</option><option>TP9</option><option>TP10</option>
        </select>
      </label>
      <button class="min-h-11 rounded border border-slate-300 px-3 disabled:opacity-40" disabled={busy || dirty || epoch === 0} on:click={() => move(epoch - 1)}>Previous epoch</button>
      <button class="min-h-11 rounded border border-slate-300 px-3 disabled:opacity-40" disabled={busy || dirty || epoch >= (review?.epoch_count ?? 1) - 1} on:click={() => move(epoch + 1)}>Next epoch</button>
      <button class="min-h-11 rounded border border-amber-300 bg-amber-50 px-3 disabled:opacity-40" disabled={busy || dirty || nextFlagged === undefined} on:click={() => nextFlagged !== undefined && move(nextFlagged)}>Next flagged epoch</button>
      <button class="min-h-11 rounded border border-slate-300 px-3 disabled:opacity-40" disabled={busy} on:click={load}>Reload evidence</button>
    </div>
    {#if review && review.epoch_count > 1}
      <label class="mt-4 grid gap-1 text-xs text-slate-600">Review timeline · epoch {epoch + 1} of {review.epoch_count}
        <input type="range" min="0" max={review.epoch_count - 1} step="1" value={epoch} disabled={busy || dirty} on:change={(event) => move(Number(event.currentTarget.value))} />
      </label>
    {/if}
    <p class="mt-3 text-sm font-semibold" role="status">{busy ? 'Loading or saving…' : `Epoch ${epoch + 1} · ${review ? Math.round(review.epoch.onset_s / 60) : 0} min into the night · ${review?.flagged_indices.length ?? 0} flagged`}</p>
    {#if error}<p class="mt-2 text-sm text-red-700" role="alert">{error}</p>{/if}
    {#if review && !busy}
      {#if review.waveform.status === 'ok' && points}
        <svg viewBox="0 0 1000 120" role="img" aria-label={`${channel} waveform for epoch ${epoch + 1}`} class="mt-3 h-40 w-full rounded bg-slate-950"><polyline points={points} fill="none" stroke="#93c5fd" stroke-width="1.5" /></svg>
        <p class="mt-1 text-xs text-slate-500">{channel} · {review.waveform.units ?? 'µV'} · auto-scaled, downsampled preview from part {review.waveform.part_session_id}; consult source data for exact amplitude and timing.</p>
        {#if review.waveform.spans_capture_gap}<p class="mt-1 text-xs text-amber-700">This epoch spans a capture gap: the trace joins the EEG on both sides of the gap, as it was scored.</p>{/if}
      {:else}<p class="mt-3 rounded bg-slate-50 p-3 text-sm text-slate-600" role="alert">{review.waveform.reason ?? 'No waveform available for this interval.'}</p>{/if}
      <div class="mt-3 rounded border border-slate-200 p-3 text-sm">
        <p class="font-medium">{review.scorer.id === 'yasa_baseline' ? 'YASA whole-night' : review.scorer.id} {review.scorer.version ?? ''} · {review.scorer.eeg_derivation ?? 'unknown derivation'}</p>
        <p>{review.epoch.stage}</p>
        <p class="text-xs text-slate-500">{review.epoch.confidence != null ? `Reported confidence ${Math.round(review.epoch.confidence * 100)}% · calibration unverified` : 'Confidence unavailable (epoch left unstaged)'}</p>
        {#if review.epoch.uncertain}<p class="text-xs text-amber-800">Spans a capture gap of {Math.round(review.epoch.gap_seconds)} s; treat the stage as uncertain.</p>{/if}
        <p class="text-xs text-slate-500">Recording part {review.epoch.part_session_id}</p>
      </div>
    {/if}
    <label class="mt-4 grid gap-1 text-sm font-medium">Personal observation
      <textarea bind:value={text} on:input={(event) => drafts[`${nightId}:${epoch}`] = event.currentTarget.value} maxlength="4000" disabled={busy} rows="3" class="w-full rounded border border-slate-300 p-3 font-normal" placeholder="Movement, uncertain signal, or context to revisit…"></textarea>
    </label>
    <div class="mt-2 flex flex-wrap items-center gap-3">
      <button on:click={save} disabled={!dirty || busy} class="min-h-11 rounded bg-blue-700 px-4 text-sm font-medium text-white disabled:opacity-40">Save observation</button>
      {#if dirty}<button on:click={() => {text = savedText; delete drafts[`${nightId}:${epoch}`];}} class="min-h-11 rounded border border-slate-300 px-3 text-sm">Discard draft</button><span class="text-xs text-amber-800">Save or discard before changing epoch.</span>{/if}
      <span class="text-xs text-slate-600" role="status">{notice}</span>
    </div>
    {#if selectedNotes.length}<details class="mt-3 text-xs text-slate-600"><summary>Observation history ({selectedNotes.length})</summary>{#each selectedNotes as note}<p class="mt-2 whitespace-pre-wrap">{note.updated_at} · {note.author} · revision {note.revision}\n{note.text || '(cleared)'}</p>{/each}</details>{/if}
  {/if}
</section>
