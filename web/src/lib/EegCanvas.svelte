<script lang="ts">
  import { onMount } from 'svelte';
  import type { MuseChannel } from './types';
  import { CHANNELS } from './types';

  export let samples: Record<MuseChannel, number[]>;
  export let connected = false;
  export let stale = false;

  let canvas: HTMLCanvasElement;
  let width = 0;
  let height = 0;
  let frame: number | undefined;

  const labelWidth = 56;
  const traceColors: Record<MuseChannel, string> = {
    TP9: '#60a5fa',
    AF7: '#fb923c',
    AF8: '#4ade80',
    TP10: '#c084fc'
  };

  $: {
    samples;
    connected;
    stale;
    scheduleDraw();
  }

  onMount(() => {
    const observer = new ResizeObserver(([entry]) => {
      if (!entry) {
        return;
      }

      width = entry.contentRect.width;
      height = entry.contentRect.height;
      scheduleDraw();
    });

    observer.observe(canvas);
    scheduleDraw();

    return () => {
      observer.disconnect();
      if (frame !== undefined) {
        cancelAnimationFrame(frame);
      }
    };
  });

  function scheduleDraw() {
    if (!canvas || frame !== undefined) {
      return;
    }

    frame = requestAnimationFrame(() => {
      frame = undefined;
      draw();
    });
  }

  function draw() {
    if (!canvas) {
      return;
    }

    if (width === 0 || height === 0) {
      const rect = canvas.getBoundingClientRect();
      width = rect.width;
      height = rect.height;
    }

    const ratio = window.devicePixelRatio || 1;
    const pixelWidth = Math.max(1, Math.round(width * ratio));
    const pixelHeight = Math.max(1, Math.round(height * ratio));

    if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
      canvas.width = pixelWidth;
      canvas.height = pixelHeight;
    }

    const context = canvas.getContext('2d');
    if (!context) {
      return;
    }

    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    context.clearRect(0, 0, width, height);
    context.fillStyle = '#090f1a';
    context.fillRect(0, 0, width, height);

    const plotWidth = Math.max(0, width - labelWidth);
    const laneHeight = height / CHANNELS.length;

    drawGrid(context, plotWidth, laneHeight);

    CHANNELS.forEach((channel, index) => {
      const yTop = index * laneHeight;
      const yMid = yTop + laneHeight / 2;

      context.fillStyle = '#0d1624';
      context.fillRect(0, yTop, labelWidth, laneHeight);

      context.fillStyle = traceColors[channel];
      context.font = '600 11px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
      context.textBaseline = 'middle';
      context.fillText(channel, 12, yMid);

      context.strokeStyle = '#243247';
      context.lineWidth = 1;
      context.beginPath();
      context.moveTo(labelWidth, yMid + 0.5);
      context.lineTo(width, yMid + 0.5);
      context.stroke();

      drawTrace(
        context,
        samples[channel],
        traceColors[channel],
        labelWidth,
        yMid,
        plotWidth,
        laneHeight * 0.34
      );
    });

    context.strokeStyle = '#334155';
    context.beginPath();
    context.moveTo(labelWidth + 0.5, 0);
    context.lineTo(labelWidth + 0.5, height);
    context.stroke();

    if (!hasSamples(samples)) {
      drawEmptyState(context);
    }
  }

  function drawGrid(context: CanvasRenderingContext2D, plotWidth: number, laneHeight: number) {
    context.lineWidth = 1;

    for (let x = 24; x < plotWidth; x += 24) {
      const major = x % 96 === 0;
      context.strokeStyle = major ? '#253348' : '#172235';
      context.beginPath();
      context.moveTo(labelWidth + x + 0.5, 0);
      context.lineTo(labelWidth + x + 0.5, height);
      context.stroke();
    }

    CHANNELS.forEach((_, index) => {
      const yTop = index * laneHeight;

      for (let division = 1; division < 4; division += 1) {
        const y = yTop + (laneHeight * division) / 4;
        context.strokeStyle = division === 2 ? '#243247' : '#162133';
        context.beginPath();
        context.moveTo(labelWidth, y + 0.5);
        context.lineTo(width, y + 0.5);
        context.stroke();
      }

      if (index > 0) {
        context.strokeStyle = '#344258';
        context.beginPath();
        context.moveTo(0, yTop + 0.5);
        context.lineTo(width, yTop + 0.5);
        context.stroke();
      }
    });
  }

  function drawTrace(
    context: CanvasRenderingContext2D,
    values: number[],
    color: string,
    xStart: number,
    yMid: number,
    traceWidth: number,
    amplitude: number
  ) {
    if (values.length < 2 || traceWidth <= 0) {
      return;
    }

    const recent = values.slice(-900);
    const min = Math.min(...recent);
    const max = Math.max(...recent);
    const span = Math.max(1, max - min);

    context.save();
    context.beginPath();
    context.rect(xStart, yMid - amplitude - 2, traceWidth, amplitude * 2 + 4);
    context.clip();

    context.strokeStyle = color;
    context.globalAlpha = stale ? 0.3 : 1;
    context.lineWidth = 1.25;
    context.lineJoin = 'round';
    context.beginPath();

    recent.forEach((value, index) => {
      const x = xStart + (index / Math.max(1, recent.length - 1)) * traceWidth;
      const normalized = (value - min) / span - 0.5;
      const y = yMid - normalized * amplitude * 2;

      if (index === 0) {
        context.moveTo(x, y);
      } else {
        context.lineTo(x, y);
      }
    });

    context.stroke();
    context.restore();
  }

  function drawEmptyState(context: CanvasRenderingContext2D) {
    const message = connected ? 'WAITING FOR LIVE EEG' : 'LIVE STREAM DISCONNECTED';
    const centerX = labelWidth + (width - labelWidth) / 2;
    const centerY = height / 2;

    context.font = '600 11px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
    context.textAlign = 'center';
    context.textBaseline = 'middle';

    const boxWidth = context.measureText(message).width + 28;
    context.fillStyle = 'rgba(9, 15, 26, 0.88)';
    context.fillRect(centerX - boxWidth / 2, centerY - 18, boxWidth, 36);
    context.strokeStyle = connected ? '#334155' : '#7f1d1d';
    context.strokeRect(centerX - boxWidth / 2 + 0.5, centerY - 17.5, boxWidth - 1, 35);

    context.fillStyle = connected ? '#94a3b8' : '#fca5a5';
    context.fillText(message, centerX, centerY);
    context.textAlign = 'start';
  }

  function hasSamples(value: Record<MuseChannel, number[]>) {
    return CHANNELS.some((channel) => value[channel].length > 0);
  }
</script>

<canvas
  bind:this={canvas}
  aria-label="Live EEG traces for TP9, AF7, AF8, and TP10"
  class="block h-64 w-full rounded-xl border border-slate-800 bg-slate-950 shadow-inner sm:h-80 lg:h-96"
></canvas>
