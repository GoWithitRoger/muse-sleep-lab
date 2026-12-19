<script lang="ts">
  import { ChevronDown } from '@lucide/svelte';
  import type { SessionRecord } from './types';

  export let nights: SessionRecord[] = [];
  export let selectedId = '';
  let browseOpen = false;
  $: ordered = nights.toSorted((a, b) => dateValue(b.startedAt) - dateValue(a.startedAt));
  $: selectedNight = ordered.find((night) => night.id === selectedId) ?? ordered[0] ?? null;
  function dateValue(value: string | null) { const parsed = value ? Date.parse(value) : Number.NEGATIVE_INFINITY; return Number.isFinite(parsed) ? parsed : Number.NEGATIVE_INFINITY; }
  function date(value: string | null) { if (!value) return 'Date unknown'; const parsed = new Date(value); return Number.isNaN(parsed.getTime()) ? value : new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(parsed); }
  function duration(seconds: number | null) { if (seconds === null || !Number.isFinite(seconds)) return 'unknown duration'; const value = Math.max(0, Math.round(seconds)); const hours = Math.floor(value / 3600); return hours ? `${hours}h ${Math.floor((value % 3600) / 60)}m` : `${Math.floor(value / 60)}m`; }
  function optionLabel(night: SessionRecord) { return `${date(night.startedAt)} · ${duration(night.recordedDurationSeconds ?? night.durationSeconds)} · ${night.partCount} ${night.partCount === 1 ? 'part' : 'parts'}`; }
</script>

<section class="min-w-0" aria-labelledby="results-selector-title">
  <div class="flex items-center justify-between gap-3"><div><p class="text-xs font-semibold uppercase tracking-[0.14em] text-slate-500">Results</p><h2 id="results-selector-title" class="mt-1 text-lg font-semibold text-slate-950">Choose a night</h2></div><span class="text-xs text-slate-500">{ordered.length} available</span></div>
  {#if ordered.length === 0}
    <div class="mt-3 rounded-lg border border-dashed border-slate-300 bg-slate-50 px-3 py-4 text-sm text-slate-600">No recorded nights yet.</div>
  {:else}
    <label class="mt-3 block"><span class="sr-only">Selected night</span><select value={selectedNight.id} on:change={(event) => selectedId = (event.currentTarget as HTMLSelectElement).value} class="min-h-11 w-full rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-950 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600">{#each ordered as night (night.id)}<option value={night.id}>{optionLabel(night)}</option>{/each}</select></label>
    {#if selectedNight}<p class="mt-2 text-xs text-slate-500">{selectedNight.label ?? 'Selected night'} · {selectedNight.status} · {selectedNight.board ?? 'board unknown'}</p>{/if}
    <details bind:open={browseOpen} class="mt-2"><summary class="inline-flex cursor-pointer items-center gap-1 text-xs font-medium text-slate-600 hover:text-slate-900"><ChevronDown size={13} aria-hidden="true" /> Browse night IDs</summary><div class="mt-2 max-h-40 overflow-y-auto rounded border border-slate-200 bg-slate-50 p-2">{#each ordered as night (night.id)}<button type="button" class="block w-full rounded px-2 py-1 text-left font-mono text-[11px] hover:bg-white" on:click={() => selectedId = night.id}>{night.id}</button>{/each}</div></details>
  {/if}
</section>
