<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { Square, Wifi, Battery, Moon } from '@lucide/svelte';

  export let status = '';
  export let sessionLabel = '';
  export let elapsed = '—';
  export let durableSamples = 0;
  export let lastSampleAt: number | null = null;
  export let nowMs = Date.now();
  export let fresh = false;
  export let battery: number | null = null;
  export let stopDisabled = false;
  export let error = '';
  export let active = false;

  const dispatch = createEventDispatcher<{ exit: void; stop: void }>();
  $: sampleAge = lastSampleAt === null ? null : Math.max(0, nowMs - lastSampleAt);
  $: freshness = sampleAge === null ? 'Waiting for EEG' : fresh ? 'Samples arriving' : `Last sample ${formatAge(sampleAge)} ago`;
  $: freshnessClass = fresh ? 'text-emerald-300' : 'text-amber-300';
  $: activityLabel = status === 'Saving artifacts' || status === 'Stopping' ? 'Finalization in progress' : active ? 'Capture in progress' : 'Recorder idle';

  function formatAge(ms: number) {
    const seconds = Math.floor(ms / 1000);
    return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  }
</script>

<section class="rounded-xl border border-slate-700 bg-slate-950 px-4 py-4 text-slate-100 shadow-sm" aria-labelledby="quiet-capture-title">
  <div class="flex items-start justify-between gap-3">
    <div class="min-w-0">
      <div class="flex items-center gap-2 text-xs font-semibold uppercase tracking-[0.16em] text-slate-400">
        <Moon size={14} aria-hidden="true" /> Quiet capture
      </div>
      <h2 id="quiet-capture-title" class="mt-2 truncate text-base font-semibold">{sessionLabel || 'Current session'}</h2>
      <p class="mt-1 text-xs text-slate-400">Low brightness mode · {activityLabel}</p>
    </div>
    <span class="shrink-0 rounded-full border border-slate-700 px-2 py-1 text-xs font-medium text-slate-300">{status || 'Unknown status'}</span>
  </div>

  <div class="mt-5 grid grid-cols-2 gap-3 sm:grid-cols-4">
    <div><p class="text-xs text-slate-400">Elapsed</p><p class="mt-1 font-mono text-lg">{elapsed}</p></div>
    <div><p class="text-xs text-slate-400">Durable samples</p><p class="mt-1 font-mono text-lg">{durableSamples.toLocaleString()}</p></div>
    <div><p class="text-xs text-slate-400">Sample freshness</p><p class={`mt-1 text-sm font-medium ${freshnessClass}`}>{freshness}</p></div>
    <div><p class="text-xs text-slate-400">Battery</p><p class="mt-1 flex items-center gap-1 text-sm font-medium"><Battery size={15} aria-hidden="true" />{battery === null ? 'Unknown' : `${Math.round(Math.max(0, Math.min(100, battery)))}%`}</p></div>
  </div>

  {#if error}
    <div class="mt-4 rounded-lg border border-rose-900 bg-rose-950/60 px-3 py-2 text-sm text-rose-200" role="alert">{error}</div>
  {/if}
  <div class="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-slate-800 pt-3">
    <p class="flex items-center gap-1 text-xs text-slate-400"><Wifi size={13} aria-hidden="true" /> {activityLabel}</p>
    <div class="flex gap-2">
      {#if active}<button type="button" disabled={stopDisabled} on:click={() => dispatch('stop')} class="inline-flex min-h-9 items-center gap-2 rounded-lg border border-rose-800 px-3 py-2 text-sm font-medium text-rose-200 hover:bg-rose-950 disabled:cursor-not-allowed disabled:opacity-50"><Square size={14} aria-hidden="true" /> Stop capture</button>{/if}
      <button type="button" on:click={() => dispatch('exit')} class="min-h-9 rounded-lg border border-slate-700 px-3 py-2 text-sm font-medium text-slate-200 hover:bg-slate-900">Exit quiet mode</button>
    </div>
  </div>
  <p class="mt-3 text-[11px] leading-4 text-slate-500">Research aid only; sleep stages are not medical advice. Quiet mode does not send notifications.</p>
</section>
