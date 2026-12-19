<script lang="ts">
  import { onMount } from 'svelte';
  import Hypnogram from './Hypnogram.svelte';
  import { clearSummaries, loadSummaries, saveSummaries, sortNewestFirst } from './store';
  import {
    formatClock,
    formatDuration,
    formatPercent,
    longestSleepStretch,
    moonLitPath,
    moonPhase,
    nightLabel,
    nightTag,
    parseImport,
    rowMinutes,
    scorerName,
    trustLevel,
    type ResultsSummary,
    type StageView
  } from './summary';

  let summaries = $state<ResultsSummary[]>([]);
  let selectedId = $state<string | null>(null);
  let tab = $state<'night' | 'trends'>('night');
  let view = $state<StageView>('consumer');
  let message = $state<string | null>(null);
  let fileInput: HTMLInputElement | undefined = $state();
  let removeDialog: HTMLDialogElement | undefined = $state();

  const isLocalLabCenter = ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname);
  const night = $derived(summaries.find((item) => item.night.id === selectedId) ?? summaries[0] ?? null);
  const trust = $derived(night ? trustLevel(night) : 'ok');
  const stretch = $derived(night ? longestSleepStretch(night) : null);
  const breakdown = $derived(night ? rowMinutes(night, view) : []);
  const asleepMin = $derived(night?.metrics.total_sleep_min ?? null);
  const recent = $derived(summaries.slice(0, 7));
  const maxTrendMin = $derived(Math.max(60, ...recent.map((item) => item.metrics.time_in_bed_min ?? 0)));
  const avgAsleep = $derived(
    recent.length ? recent.reduce((sum, item) => sum + (item.metrics.total_sleep_min ?? 0), 0) / recent.length : null
  );

  const TRUST_COPY = {
    ok: { label: 'Consistent estimate', tone: 'ok' },
    review: { label: 'Review before trusting', tone: 'review' },
    low: { label: 'Low confidence', tone: 'low' }
  } as const;

  onMount(async () => {
    try {
      summaries = await loadSummaries();
    } catch {
      message = 'Local storage is unavailable in this browser mode.';
    }
  });

  async function importFile(event: Event) {
    const file = (event.currentTarget as HTMLInputElement).files?.[0];
    if (!file) {
      return;
    }
    try {
      const items = parseImport(JSON.parse(await file.text()));
      await saveSummaries(items);
      summaries = await loadSummaries();
      selectedId = items[0]?.night.id ?? null;
      message = `Imported ${items.length} night${items.length === 1 ? '' : 's'}. Sleep well.`;
    } catch (error) {
      message = error instanceof Error ? error.message : 'Import failed.';
    }
  }

  // Same-origin pull when served by the Mac's loopback Lab Center.
  async function syncFromLabCenter() {
    message = 'Syncing…';
    try {
      const catalogResponse = await fetch('/api/nights', { credentials: 'include' });
      if (!catalogResponse.ok) {
        message =
          catalogResponse.status === 401
            ? 'Open the Lab Center on this Mac first, then sync again.'
            : `The Lab Center refused the request (${catalogResponse.status}).`;
        return;
      }
      const catalog = await catalogResponse.json();
      const nights = (catalog.nights ?? []) as { id: string }[];
      const pulled: ResultsSummary[] = [];
      for (const item of nights) {
        const response = await fetch(`/api/nights/${encodeURIComponent(item.id)}/summary`, {
          credentials: 'include'
        });
        if (response.status === 200) {
          pulled.push(...parseImport((await response.json()).summary).filter((entry) => entry.hypnogram.stages.length));
        }
      }
      await saveSummaries(pulled);
      summaries = sortNewestFirst(await loadSummaries());
      message = `Synced ${pulled.length} night${pulled.length === 1 ? '' : 's'}.`;
    } catch {
      message = 'Could not reach the local Lab Center.';
    }
  }

  async function handleRemoveDialogClose() {
    if (!removeDialog) {
      return;
    }
    // Esc and click-outside close with an empty returnValue; reset it so a stale choice cannot leak.
    const choice = removeDialog.returnValue;
    removeDialog.returnValue = '';
    if (choice !== 'remove') {
      return;
    }
    try {
      await clearSummaries();
      summaries = [];
      selectedId = null;
      message = 'Removed all nights from this device.';
    } catch (error) {
      message = `Could not remove nights: ${error instanceof Error ? error.message : String(error)}`;
    }
  }
</script>

{#snippet moon(iso: string | null)}
  {@const phase = iso ? moonPhase(iso) : null}
  {#if phase}
    <svg class="moon" viewBox="0 0 20 20" role="img" aria-label={phase.name.endsWith('Moon') ? phase.name : `${phase.name} moon`}>
      <title>{phase.name}</title>
      <circle cx="10" cy="10" r="9" fill="currentColor" opacity="0.22" />
      <path d={moonLitPath(phase.fraction)} fill="currentColor" />
    </svg>
  {/if}
{/snippet}

<main>
  <header>
    <div>
      <p class="eyebrow">Muse Sleep Lab</p>
      <h1>{tab === 'night' ? 'Sleep' : 'Trends'}</h1>
    </div>
    <div class="actions">
      {#if isLocalLabCenter}
        <button class="ghost" onclick={syncFromLabCenter}>Sync</button>
      {/if}
      <button class="ghost" onclick={() => fileInput?.click()}>Import</button>
      <input bind:this={fileInput} type="file" accept="application/json,.json" hidden onchange={importFile} />
    </div>
  </header>

  {#if message}
    <p class="toast" role="status">{message}</p>
  {/if}

  {#if !night}
    <section class="card empty">
      <h2>No nights here yet</h2>
      <p>
        Tap <strong>Sync</strong> while the Lab Center is running, or <strong>Import</strong> a snapshot made with
        <code>scripts/export_results_snapshot.py</code>. Results stay on this device.
      </p>
    </section>
  {:else if tab === 'night'}
    <nav class="night-picker" aria-label="Choose night">
      {#each summaries as item (item.night.id)}
        <button
          aria-current={item.night.id === night.night.id ? 'true' : undefined}
          onclick={() => (selectedId = item.night.id)}
        >
          {@render moon(item.night.started_at)}{nightLabel(item)}
          {#if nightTag(item)}<span class="tag">{nightTag(item)}</span>{/if}
        </button>
      {/each}
    </nav>

    <section class="card hero sky">
      <div class={`trust ${TRUST_COPY[trust].tone}`}>{TRUST_COPY[trust].label}</div>
      <p class="label">{@render moon(night.night.started_at)}Time asleep</p>
      <p class="big">{formatDuration(asleepMin)}</p>
      <p class="sub">
        of {formatDuration(night.metrics.time_in_bed_min)} in bed · {formatClock(night.night.started_at)} –
        {formatClock(night.night.started_at, (night.metrics.time_in_bed_min ?? 0) * 60)}
      </p>
      <p class="sub">
        Recorded {formatDuration(night.metrics.recorded_min)} of {formatDuration(night.metrics.time_in_bed_min)} ·
        {formatDuration(night.metrics.not_recorded_min)} not recorded
      </p>
    </section>

    <section class="card">
      <div class="card-head">
        <h2>Stages</h2>
        <div class="segmented" role="group" aria-label="Stage labels">
          <button aria-pressed={view === 'consumer'} onclick={() => (view = 'consumer')}>Simple</button>
          <button aria-pressed={view === 'clinical'} onclick={() => (view = 'clinical')}>AASM</button>
        </div>
      </div>
      <Hypnogram summary={night} {view} />

      <ul class="breakdown">
        {#each breakdown as { row, minutes }}
          <li>
            <span class="dot" style:background={row.color}></span>
            <span class="name">{row.label}</span>
            <span class="bar"><span style:width={`${(minutes / (night.metrics.time_in_bed_min || 1)) * 100}%`} style:background={row.color}></span></span>
            <span class="value">{formatDuration(minutes)}</span>
          </li>
        {/each}
      </ul>
    </section>

    <section class="grid">
      {#if stretch}
        <div class="card metric">
          <p class="label">Longest stretch</p>
          <p class="value">{formatDuration(stretch.minutes)}</p>
          <p class="sub">from {formatClock(night.night.started_at, stretch.startOffsetS)}</p>
        </div>
      {/if}
      <div class="card metric">
        <p class="label">Asleep (of staged time)</p>
        <p class="value">{formatPercent(night.metrics.sleep_share_of_staged_pct)}</p>
      </div>
      {#if night.metrics.sleep_onset_latency_min != null}
        <div class="card metric">
          <p class="label">Fell asleep in</p>
          <p class="value">{formatDuration(night.metrics.sleep_onset_latency_min)}</p>
        </div>
      {/if}
      <div class="card metric">
        <p class="label">Awake after onset</p>
        <p class="value">{formatDuration(night.metrics.waso_min)}</p>
      </div>
      {#if night.metrics.stage_latency_min.N3 != null}
        <div class="card metric">
          <p class="label">First deep</p>
          <p class="value">{formatDuration(night.metrics.stage_latency_min.N3)}</p>
        </div>
      {/if}
      {#if night.metrics.stage_latency_min.REM != null}
        <div class="card metric">
          <p class="label">First REM</p>
          <p class="value">{formatDuration(night.metrics.stage_latency_min.REM)}</p>
        </div>
      {/if}
    </section>

    {#if night.synthetic_reference}
      <section class="card">
        <h2>Scorer vs. synthetic truth</h2>
        <p class="hint">This night was generated from a known script ({night.synthetic_reference.scenario}). Large gaps show scorer error, not your sleep.</p>
        <table>
          <thead><tr><th></th><th>Truth</th><th>Scored</th></tr></thead>
          <tbody>
            {#each ['W', 'N1', 'N2', 'N3', 'REM'] as const as stage}
              <tr>
                <td>{stage}</td>
                <td>{formatDuration(night.synthetic_reference.stage_minutes[stage] ?? 0)}</td>
                <td>{formatDuration(night.metrics.stage_minutes[stage])}</td>
              </tr>
            {/each}
          </tbody>
        </table>
      </section>
    {/if}

    <section class="card">
      <h2>How much to trust this</h2>
      {#if night.validation?.status === 'user_disputed'}
        <p class="disputed" role="alert">
          You marked this night unreliable{#if night.validation.reason}: {night.validation.reason}{/if}
        </p>
      {/if}
      <dl class="facts">
        <dt>Signal quality</dt>
        <dd>
          {#each night.signal_quality.channels as channel}
            <span class="chip">{channel.channel} {formatPercent((channel.artifact_fraction ?? 0) * 100)} artifact</span>
          {/each}
        </dd>
        <dt>Mean confidence</dt>
        <dd>{formatPercent((night.confidence.mean ?? 0) * 100)} · {night.confidence.low_confidence_epochs} low epochs</dd>
        <dt>Scorer</dt>
        <dd>{scorerName(night.scorer.id)} {night.scorer.version ?? ''}</dd>
        <dt>Not scored</dt>
        <dd>{formatPercent(night.signal_quality.unscored_fraction * 100)} of recorded time</dd>
      </dl>
      {#if night.scorer.eeg_derivation}
        <p class="hint derivation">
          Scored from {night.scorer.eeg_derivation.replace('-', '–')}{#if night.scorer.eog_derivation}
            · EOG proxy {night.scorer.eog_derivation.replace('-', '–')}{/if}
        </p>
      {/if}
      <ul class="caveats">
        {#each night.caveats as caveat}<li>{caveat}</li>{/each}
      </ul>
    </section>
  {:else}
    <section class="card hero">
      <p class="label">7-night average asleep</p>
      <p class="big">{formatDuration(avgAsleep)}</p>
      <p class="sub">{recent.length} night{recent.length === 1 ? '' : 's'} with results</p>
    </section>

    <section class="card">
      <h2>Stage composition</h2>
      <ul class="trend">
        {#each recent as item (item.night.id)}
          <li>
            <button onclick={() => { selectedId = item.night.id; tab = 'night'; }}>
              <span class="when">{nightTag(item) ?? nightLabel(item)}</span>
              <span class="stack" style:width={`${((item.metrics.time_in_bed_min ?? 0) / maxTrendMin) * 100}%`}>
                {#each rowMinutes(item, view) as { row, minutes }}
                  <span style:flex-grow={minutes} style:background={row.color}></span>
                {/each}
              </span>
              <span class="value">{formatDuration(item.metrics.total_sleep_min)}</span>
            </button>
          </li>
        {/each}
      </ul>
    </section>

    <button class="danger" onclick={() => removeDialog?.showModal()}>Remove all nights from this device</button>
  {/if}

  <dialog
    bind:this={removeDialog}
    class="confirm"
    aria-labelledby="remove-dialog-title"
    aria-describedby="remove-dialog-body"
    closedby="any"
    onclose={handleRemoveDialogClose}
  >
    <h2 id="remove-dialog-title">Remove all nights?</h2>
    <p id="remove-dialog-body">
      Every imported night is deleted from this device. Recordings and reports on the Lab Center are not touched, so
      you can sync or import them again.
    </p>
    <form method="dialog">
      <!-- In a modal destructive confirmation, initial focus belongs on the safe action. -->
      <!-- svelte-ignore a11y_autofocus -->
      <button value="cancel" class="secondary" autofocus>Cancel</button>
      <button value="remove" class="destructive">Remove</button>
    </form>
  </dialog>

  <nav class="tabbar" aria-label="Sections">
    <button aria-current={tab === 'night' ? 'page' : undefined} onclick={() => (tab = 'night')}>Night</button>
    <button aria-current={tab === 'trends' ? 'page' : undefined} onclick={() => (tab = 'trends')}>Trends</button>
  </nav>
</main>

<style>
  main {
    max-width: 560px;
    margin: 0 auto;
    padding: calc(env(safe-area-inset-top) + 12px) 16px calc(env(safe-area-inset-bottom) + 88px);
  }
  header {
    display: flex;
    justify-content: space-between;
    align-items: end;
    margin-bottom: 12px;
  }
  h1 {
    margin: 0;
    font-size: 34px;
    letter-spacing: -0.02em;
  }
  h2 {
    margin: 0 0 12px;
    font-size: 17px;
  }
  .eyebrow,
  .label {
    margin: 0;
    color: var(--muted);
    font-size: 13px;
  }
  .actions {
    display: flex;
    gap: 8px;
  }
  button {
    border: 0;
    color: inherit;
    background: none;
    cursor: pointer;
  }
  .ghost {
    padding: 6px 12px;
    border-radius: 999px;
    background: var(--surface-2);
    color: var(--accent);
    font-weight: 600;
  }
  .card {
    margin-bottom: 12px;
    padding: 16px;
    border-radius: 16px;
    background: var(--surface);
  }
  .card-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .card-head h2 {
    margin: 0;
  }
  .card:has(.card-head) :global(.hypnogram) {
    margin-top: 12px;
  }
  .hero .big {
    margin: 2px 0;
    font-size: 44px;
    font-weight: 700;
    letter-spacing: -0.02em;
    font-variant-numeric: tabular-nums;
  }
  .sub,
  .hint {
    margin: 0;
    color: var(--muted);
    font-size: 14px;
  }
  .hint {
    margin-bottom: 10px;
  }
  .trust {
    float: right;
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
  }
  .trust.ok {
    background: var(--ok-bg);
    color: var(--ok);
  }
  .trust.review {
    background: var(--warn-bg);
    color: var(--warn);
  }
  .trust.low {
    background: var(--bad-bg);
    color: var(--bad);
  }
  .night-picker {
    display: flex;
    gap: 8px;
    margin: 0 -16px 12px;
    padding: 0 16px;
    overflow-x: auto;
    scrollbar-width: none;
  }
  .night-picker button {
    flex: none;
    padding: 8px 12px;
    border-radius: 12px;
    background: var(--surface);
    color: var(--muted);
    font-size: 14px;
  }
  .night-picker button[aria-current='true'] {
    background: var(--accent);
    color: var(--on-accent);
  }
  .moon {
    width: 14px;
    height: 14px;
    margin-right: 6px;
    vertical-align: -2px;
  }
  .sky {
    position: relative;
    overflow: hidden;
    --text: #f5f5f7;
    --muted: #b9bdd6;
    --ok: #30d158;
    --warn: #ffd60a;
    --bad: #ff6961;
    color: var(--text);
    background: linear-gradient(160deg, #101a45 0%, #1a1f4d 55%, #1c1c2a 100%);
  }
  .sky > :global(*) {
    position: relative;
    z-index: 1;
  }
  .sky::before,
  .sky::after {
    content: '';
    position: absolute;
    inset: 0;
    z-index: 0;
    pointer-events: none;
    opacity: 0.75;
    animation: twinkle 7s ease-in-out infinite;
  }
  .sky::before {
    background:
      radial-gradient(1px 1px at 8% 22%, #fff, transparent),
      radial-gradient(1px 1px at 22% 78%, #fff, transparent),
      radial-gradient(1.5px 1.5px at 41% 14%, #fff, transparent),
      radial-gradient(1px 1px at 63% 84%, #fff, transparent),
      radial-gradient(1.5px 1.5px at 78% 30%, #fff, transparent),
      radial-gradient(1px 1px at 93% 66%, #fff, transparent);
  }
  .sky::after {
    animation-delay: -3.5s;
    background:
      radial-gradient(1px 1px at 14% 52%, #fff, transparent),
      radial-gradient(1.5px 1.5px at 33% 40%, #fff, transparent),
      radial-gradient(1px 1px at 52% 62%, #fff, transparent),
      radial-gradient(1px 1px at 70% 12%, #fff, transparent),
      radial-gradient(1.5px 1.5px at 86% 90%, #fff, transparent),
      radial-gradient(1px 1px at 96% 8%, #fff, transparent);
  }
  @keyframes twinkle {
    50% {
      opacity: 0.25;
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .sky::before,
    .sky::after {
      animation: none;
    }
  }
  .tag {
    margin-left: 4px;
    font-size: 10px;
    opacity: 0.8;
  }
  .segmented {
    display: flex;
    padding: 2px;
    border-radius: 9px;
    background: var(--surface-2);
  }
  .segmented button {
    padding: 4px 10px;
    border-radius: 7px;
    font-size: 13px;
    color: var(--muted);
  }
  .segmented button[aria-pressed='true'] {
    background: var(--surface-3);
    color: var(--text);
  }
  .breakdown,
  .caveats,
  .trend {
    margin: 12px 0 0;
    padding: 0;
    list-style: none;
  }
  .breakdown li {
    display: grid;
    grid-template-columns: 10px 52px 1fr 64px;
    align-items: center;
    gap: 8px;
    padding: 5px 0;
    font-size: 14px;
  }
  .dot {
    width: 10px;
    height: 10px;
    border-radius: 50%;
  }
  .bar {
    height: 6px;
    border-radius: 3px;
    background: var(--surface-2);
    overflow: hidden;
  }
  .bar span {
    display: block;
    height: 100%;
  }
  .value {
    text-align: right;
    font-variant-numeric: tabular-nums;
  }
  .grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
    margin-bottom: 12px;
  }
  .grid .card {
    margin: 0;
  }
  .metric .value {
    margin: 4px 0 0;
    text-align: left;
    font-size: 24px;
    font-weight: 650;
  }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 14px;
    font-variant-numeric: tabular-nums;
  }
  th,
  td {
    padding: 6px 0;
    border-bottom: 1px solid var(--line);
    text-align: right;
  }
  th:first-child,
  td:first-child {
    text-align: left;
  }
  th {
    color: var(--muted);
    font-weight: 500;
  }
  .facts {
    display: grid;
    grid-template-columns: auto 1fr;
    gap: 8px 12px;
    margin: 0;
    font-size: 14px;
  }
  dt {
    color: var(--muted);
  }
  dd {
    margin: 0;
    text-align: right;
  }
  .chip {
    display: inline-block;
    margin-left: 4px;
    padding: 1px 6px;
    border-radius: 6px;
    font-size: 12px;
    background: var(--surface-2);
  }
  .derivation {
    margin: 12px 0 0;
  }
  .disputed {
    margin: 0 0 12px;
    padding: 8px 12px;
    border-radius: 8px;
    background: var(--bad-bg);
    color: var(--bad);
    font-size: 14px;
    font-weight: 600;
  }
  .caveats li {
    margin-top: 8px;
    padding-left: 12px;
    border-left: 2px solid var(--line);
    color: var(--muted);
    font-size: 13px;
  }
  .trend li button {
    display: grid;
    grid-template-columns: 112px 1fr 64px;
    align-items: center;
    gap: 8px;
    width: 100%;
    padding: 8px 0;
    font-size: 14px;
    text-align: left;
  }
  .when {
    overflow: hidden;
    color: var(--muted);
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .stack {
    display: flex;
    height: 14px;
    border-radius: 4px;
    overflow: hidden;
  }
  .stack span {
    flex-basis: 0;
  }
  .empty p {
    margin: 0;
    color: var(--muted);
    line-height: 1.5;
  }
  code {
    font-size: 13px;
    color: var(--text);
  }
  .toast {
    margin: 0 0 12px;
    padding: 10px 12px;
    border-radius: 12px;
    background: var(--surface-2);
    font-size: 14px;
  }
  .danger {
    width: 100%;
    padding: 12px;
    border-radius: 12px;
    background: var(--surface);
    color: var(--bad);
  }
  .confirm {
    width: min(100% - 32px, 360px);
    padding: 20px;
    border: 0;
    border-radius: 16px;
    background: var(--surface);
    color: var(--text);
  }
  /* Both rules: without them, scrolling over the backdrop or inside the dialog scrolls the page behind it. */
  .confirm:modal {
    overscroll-behavior: contain;
  }
  .confirm::backdrop {
    overflow: hidden;
    overscroll-behavior: contain;
    background: rgb(0 0 0 / 0.5);
  }
  .confirm h2 {
    margin: 0 0 8px;
    font-size: 17px;
  }
  .confirm p {
    margin: 0;
    color: var(--muted);
    font-size: 14px;
    line-height: 1.45;
  }
  .confirm form {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 8px;
    margin-top: 16px;
  }
  .confirm button {
    padding: 11px;
    border-radius: 12px;
    font-weight: 600;
  }
  .confirm .secondary {
    background: var(--surface-2);
    color: var(--text);
  }
  .confirm .destructive {
    background: var(--bad-bg);
    color: var(--bad);
  }
  .tabbar {
    position: fixed;
    left: 0;
    right: 0;
    bottom: 0;
    display: flex;
    justify-content: center;
    gap: 48px;
    padding: 10px 0 calc(env(safe-area-inset-bottom) + 10px);
    border-top: 1px solid var(--line);
    background: var(--tabbar);
    backdrop-filter: blur(20px);
    -webkit-backdrop-filter: blur(20px);
  }
  .tabbar button {
    padding: 6px 12px;
    color: var(--muted);
    font-size: 13px;
    font-weight: 600;
  }
  .tabbar button[aria-current='page'] {
    color: var(--accent);
  }
</style>
