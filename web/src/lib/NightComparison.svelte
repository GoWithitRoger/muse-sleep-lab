<script lang="ts">
  import { GitCompare, Info } from '@lucide/svelte';
  import { createEventDispatcher } from 'svelte';
  import type { SessionRecord } from './types';

  export let nights: SessionRecord[] = [];
  export let selectedIds: string[] = [];
  const dispatch = createEventDispatcher<{ selectionChange: string[] }>();
  let source: 'hardware' | 'synthetic' = 'hardware';
  $: eligible = nights.filter((night) => ((night.board ?? '').toLowerCase().includes('synthetic') ? 'synthetic' : 'hardware') === source);
  $: selected = eligible.filter((night) => selectedIds.includes(night.id)).slice(0, 3);
  function toggle(id: string) {
    selectedIds = selectedIds.includes(id) ? selectedIds.filter((value) => value !== id) : selectedIds.length < 3 ? [...selectedIds, id] : selectedIds;
    dispatch('selectionChange', selectedIds);
  }
  function date(value: string | null) { return value ? new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' }).format(new Date(value)) : 'Date unknown'; }
  function duration(seconds: number | null) { if (seconds === null) return 'Unknown'; const value = Math.max(0, Math.round(seconds)); return value < 3600 ? `${Math.floor(value / 60)}m` : `${Math.floor(value / 3600)}h ${Math.floor((value % 3600) / 60)}m`; }
  function coverage(night: SessionRecord) { return night.coverageFraction === null ? 'Unknown' : `${Math.round(Math.max(0, Math.min(1, night.coverageFraction)) * 100)}%`; }
</script>

<details class="min-w-0 rounded-xl border border-slate-200 bg-white p-4" aria-labelledby="night-comparison-title">
  <summary class="flex cursor-pointer list-none items-center justify-between gap-3"><span class="flex items-center gap-2"><GitCompare size={15} aria-hidden="true" class="text-slate-500" /><span><span class="block text-xs font-semibold uppercase tracking-[0.14em] text-slate-500">Optional</span><span id="night-comparison-title" class="mt-1 block text-base font-semibold text-slate-950">Compare nights</span></span></span><span class="text-xs text-slate-500">Up to 3</span></summary>
  <div class="mt-4 border-t border-slate-100 pt-4"><div class="flex flex-wrap items-center justify-between gap-2"><p class="text-sm text-slate-600">Select dates to compare acquisition evidence.</p><label class="text-xs font-medium text-slate-700">Source <select bind:value={source} class="ml-1 rounded border border-slate-300 px-2 py-1.5"><option value="hardware">Hardware</option><option value="synthetic">Synthetic</option></select></label></div>
    {#if eligible.length === 0}<p class="mt-3 rounded border border-dashed border-slate-300 bg-slate-50 px-3 py-3 text-sm text-slate-600">No {source} nights available.</p>{:else}<div class="mt-3 grid max-h-48 gap-2 overflow-y-auto sm:grid-cols-2 lg:grid-cols-3">{#each eligible as night (night.id)}<label class="flex min-w-0 items-start gap-2 rounded border border-slate-200 px-2.5 py-2 text-sm hover:bg-slate-50"><input type="checkbox" checked={selectedIds.includes(night.id)} disabled={!selectedIds.includes(night.id) && selectedIds.length >= 3} on:change={() => toggle(night.id)} class="mt-1 h-4 w-4 rounded border-slate-300 text-blue-700" /><span class="min-w-0"><span class="block truncate font-medium text-slate-900">{date(night.startedAt)}</span><span class="block truncate text-xs text-slate-500">{duration(night.recordedDurationSeconds ?? night.durationSeconds)} · {night.partCount} parts</span></span></label>{/each}</div>{/if}
    {#if selected.length > 0}<div class="mt-3 overflow-x-auto rounded border border-slate-200"><table class="min-w-[600px] w-full text-left text-xs"><thead class="bg-slate-50 text-slate-500"><tr><th class="px-2 py-2">Measure</th>{#each selected as night}<th class="px-2 py-2">{date(night.startedAt)}</th>{/each}</tr></thead><tbody class="divide-y divide-slate-200"><tr><th class="px-2 py-2 font-medium">Captured</th>{#each selected as night}<td class="px-2 py-2">{duration(night.recordedDurationSeconds)}</td>{/each}</tr><tr><th class="px-2 py-2 font-medium">Coverage</th>{#each selected as night}<td class="px-2 py-2">{coverage(night)}</td>{/each}</tr><tr><th class="px-2 py-2 font-medium">Parts / failed</th>{#each selected as night}<td class="px-2 py-2">{night.partCount} / {night.failedPartCount}</td>{/each}</tr></tbody></table></div>{:else}<p class="mt-3 text-xs text-slate-500">No comparison selected.</p>{/if}
    <p class="mt-3 flex items-start gap-1 text-xs text-slate-500"><Info size={13} aria-hidden="true" class="mt-0.5 shrink-0" /> Acquisition evidence only; comparison does not average partial data.</p>
  </div>
</details>
