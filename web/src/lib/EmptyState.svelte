<script lang="ts">
  export let title: string;
  export let message: string;
  export let className = '';
</script>

<div class={`rounded-xl border border-dashed border-slate-300 bg-slate-50 px-4 py-5 ${className}`}>
  <p class="text-sm font-semibold text-slate-900">{title}</p>
  <p class="mt-1 max-w-2xl text-sm leading-6 text-slate-600 text-pretty">{message}</p>
  <slot />
</div>
