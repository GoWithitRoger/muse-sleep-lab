<script lang="ts">
  export let label: string;
  export let value: number | null = null;

  $: progress = Math.max(0, Math.min(100, Math.round(value ?? 0)));
</script>

<progress class="mt-4" max="100" value={progress} aria-label={label}></progress>

<style>
  progress {
    /* appearance: none is required before the track and fill can be restyled. */
    appearance: none;
    display: block;
    inline-size: 100%;
    block-size: 0.375rem;
    border: 0 solid;
    border-radius: 9999px;
    overflow: clip;
    background: color-mix(in oklab, var(--color-slate-200) 80%, transparent);
  }

  /* Let the track styled on <progress> show through in WebKit/Blink. */
  progress::-webkit-progress-bar {
    background: transparent;
  }

  /* WebKit and Firefox fill rules must stay separate: a grouped selector is dropped as invalid. */
  progress::-webkit-progress-value {
    background: var(--color-blue-500);
    border-radius: 9999px;
  }

  progress::-moz-progress-bar {
    background: var(--color-blue-500);
    border-radius: 9999px;
  }
</style>
