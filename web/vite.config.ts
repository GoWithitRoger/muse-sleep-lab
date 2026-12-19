import { svelte } from '@sveltejs/vite-plugin-svelte';
import tailwindcss from '@tailwindcss/vite';
import { resolve } from 'node:path';
import { defineConfig, loadEnv } from 'vite';

function websocketTarget(target: string) {
  return target.replace(/^http:/, 'ws:').replace(/^https:/, 'wss:');
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '');
  const apiTarget = env.VITE_DEV_API_TARGET || 'http://localhost:8765';

  return {
    plugins: [tailwindcss(), svelte()],
    build: {
      rollupOptions: {
        input: {
          main: resolve(process.cwd(), 'index.html'),
          viewer: resolve(process.cwd(), 'viewer.html')
        }
      }
    },
    server: {
      port: 5173,
      proxy: {
        '/__muse_sleep_lab_bootstrap__': {
          target: apiTarget,
          changeOrigin: true
        },
        '/api': {
          target: apiTarget,
          changeOrigin: true
        },
        '/ws': {
          target: websocketTarget(apiTarget),
          changeOrigin: true,
          ws: true
        }
      }
    }
  };
});
