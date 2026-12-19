// Entry for the installable, read-only results viewer (viewer.html).
import './viewer.css';
import { mount } from 'svelte';
import Viewer from './Viewer.svelte';

const app = mount(Viewer, { target: document.getElementById('app') as HTMLElement });

if ('serviceWorker' in navigator && import.meta.env.PROD) {
  navigator.serviceWorker.register('./viewer-sw.js', { scope: './viewer.html' }).catch(() => {
    // Offline support is best effort; the viewer still works online.
  });
}

export default app;
