<script lang="ts">
  import { cn } from './cn';

  export let label: string;
  export let toneClass = '';
  export let className = '';
</script>

<span class={cn('shrink-0 rounded-full border px-2.5 py-1 text-xs font-semibold', toneClass, className)}>
  {label}
</span>
