<script lang="ts">
  import {
    STAGE_ROWS,
    formatClock,
    isStaged,
    rowIndexFor,
    type ResultsSummary,
    type StageView
  } from './summary';

  let { summary, view }: { summary: ResultsSummary; view: StageView } = $props();

  const ROW_H = 30;
  const BAR_H = 18;
  const CONF_H = 10;
  const LABEL_W = 46;

  let width = $state(340);
  let scrub = $state<number | null>(null);

  const rows = $derived(STAGE_ROWS[view]);
  const stages = $derived(summary.hypnogram.stages);
  const epochCount = $derived(Math.max(stages.length, 1));
  const plotW = $derived(Math.max(width - LABEL_W, 40));
  const chartH = $derived(rows.length * ROW_H);
  const xFor = (epoch: number) => LABEL_W + (epoch / epochCount) * plotW;

  // Collapse consecutive epochs on the same display row into runs; gaps get row -1.
  const runs = $derived.by(() => {
    const out: { row: number; kind: string; start: number; end: number }[] = [];
    stages.forEach((stage, index) => {
      const row = isStaged(stage) ? rowIndexFor(view, stage) : -1;
      const kind = isStaged(stage) ? 'staged' : stage;
      const last = out[out.length - 1];
      if (last && last.row === row && last.kind === kind && last.end === index) {
        last.end = index + 1;
      } else {
        out.push({ row, kind, start: index, end: index + 1 });
      }
    });
    return out;
  });

  const ticks = $derived.by(() => {
    const hours = (epochCount * summary.hypnogram.epoch_s) / 3600;
    const step = hours > 6 ? 2 : 1;
    const out: { x: number; label: string }[] = [];
    for (let hour = 0; hour <= hours + 1e-6; hour += step) {
      out.push({
        x: xFor((hour * 3600) / summary.hypnogram.epoch_s),
        label: formatClock(summary.night.started_at, hour * 3600)
      });
    }
    // The last label is end-anchored near the right edge; drop it when that
    // would overlap the previous centered label.
    const last = out[out.length - 1];
    const previous = out[out.length - 2];
    if (last && previous && last.x > width - 30 && last.x - previous.x < 90) {
      out.pop();
    }
    return out;
  });

  const scrubInfo = $derived.by(() => {
    if (scrub === null || !stages.length) {
      return null;
    }
    const stage = stages[scrub];
    const row = isStaged(stage) ? rows[rowIndexFor(view, stage)] : undefined;
    const gapLabel = stage === '-' ? 'Not recorded' : 'Unscored (artifact)';
    return {
      x: xFor(scrub + 0.5),
      time: formatClock(summary.night.started_at, scrub * summary.hypnogram.epoch_s),
      label: row?.label ?? gapLabel,
      color: row?.color ?? 'var(--stage-unknown)',
      confidence: summary.hypnogram.confidence[scrub]
    };
  });

  function onPointer(event: PointerEvent) {
    const svg = event.currentTarget as SVGSVGElement;
    const x = event.clientX - svg.getBoundingClientRect().left - LABEL_W;
    scrub = Math.min(stages.length - 1, Math.max(0, Math.floor((x / plotW) * epochCount)));
  }
</script>

<div class="hypnogram" bind:clientWidth={width}>
  <div class="scrub-readout" aria-live="polite">
    {#if scrubInfo}
      <span class="dot" style:background={scrubInfo.color}></span>
      <strong>{scrubInfo.label}</strong>
      <span>{scrubInfo.time}</span>
      {#if scrubInfo.confidence != null}
        <span class="muted">· {Math.round(scrubInfo.confidence * 100)}% confidence</span>
      {/if}
    {:else}
      <span class="muted">Touch and drag the chart to inspect epochs</span>
    {/if}
  </div>

  <svg
    {width}
    height={chartH + CONF_H + 30}
    role="img"
    aria-label="Sleep stages across the night"
    onpointerdown={onPointer}
    onpointermove={(event) => (event.buttons || event.pointerType === 'touch') && onPointer(event)}
    onpointerleave={() => (scrub = null)}
  >
    <defs>
      <pattern id="unscored-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
        <line x1="0" y1="0" x2="0" y2="6" stroke="var(--stage-unknown)" stroke-width="2" />
      </pattern>
    </defs>

    {#each rows as row, index}
      <text class="axis" x="0" y={index * ROW_H + ROW_H / 2 + 4}>{row.label}</text>
      <line class="grid" x1={LABEL_W} x2={width} y1={index * ROW_H + ROW_H / 2} y2={index * ROW_H + ROW_H / 2} />
    {/each}

    {#each runs as run}
      {#if run.kind === '-'}
        <rect class="not-recorded" x={xFor(run.start)} y="0" width={xFor(run.end) - xFor(run.start)} height={chartH} />
      {:else if run.kind === '?'}
        <rect class="unscored" x={xFor(run.start)} y="0" width={xFor(run.end) - xFor(run.start)} height={chartH} fill="url(#unscored-hatch)" />
      {/if}
    {/each}

    {#each runs as run, index}
      {#if index > 0 && runs[index - 1].end === run.start && run.row >= 0 && runs[index - 1].row >= 0}
        <line
          class="connector"
          x1={xFor(run.start)}
          x2={xFor(run.start)}
          y1={runs[index - 1].row * ROW_H + ROW_H / 2}
          y2={run.row * ROW_H + ROW_H / 2}
        />
      {/if}
    {/each}

    {#each runs as run}
      {#if run.row >= 0}
        <rect
          x={xFor(run.start)}
          y={run.row * ROW_H + (ROW_H - BAR_H) / 2}
          width={Math.max(xFor(run.end) - xFor(run.start), 1.5)}
          height={BAR_H}
          rx="4"
          fill={rows[run.row].color}
        />
      {/if}
    {/each}

    <!-- Confidence strip: brighter means the scorer was more certain. -->
    {#each summary.hypnogram.confidence as value, index}
      <rect
        x={xFor(index)}
        y={chartH + 2}
        width={plotW / epochCount + 0.5}
        height={CONF_H}
        fill="var(--confidence)"
        opacity={value == null ? 0.05 : Math.max(0.08, value)}
      />
    {/each}
    <text class="axis" x="0" y={chartH + CONF_H}>Conf.</text>

    {#each ticks as tick, index}
      <text
        class="axis"
        x={tick.x}
        y={chartH + CONF_H + 24}
        text-anchor={index === ticks.length - 1 && tick.x > width - 30 ? 'end' : 'middle'}>{tick.label}</text
      >
    {/each}

    {#if scrubInfo}
      <line class="scrub" x1={scrubInfo.x} x2={scrubInfo.x} y1="0" y2={chartH + CONF_H + 2} />
    {/if}
  </svg>
</div>

<style>
  .hypnogram {
    width: 100%;
    touch-action: pan-y;
    user-select: none;
    -webkit-user-select: none;
  }
  svg {
    display: block;
    overflow: visible;
  }
  .axis {
    fill: var(--muted);
    font-size: 11px;
  }
  .not-recorded {
    fill: var(--stage-unknown);
    opacity: 0.25;
  }
  .unscored {
    opacity: 0.5;
  }
  .grid {
    stroke: var(--line);
    stroke-dasharray: 2 4;
  }
  .connector {
    stroke: var(--connector);
    stroke-width: 1;
  }
  .scrub {
    stroke: var(--text);
    stroke-width: 1.5;
  }
  .scrub-readout {
    display: flex;
    align-items: center;
    gap: 6px;
    min-height: 22px;
    margin-bottom: 8px;
    font-size: 13px;
    font-variant-numeric: tabular-nums;
  }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
  }
  .muted {
    color: var(--muted);
  }
</style>
