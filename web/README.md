# Muse Sleep Lab Center UI

Svelte and Vite app shell for the local Muse Sleep Lab Center.

## Run

```bash
cd Muse-Sleep-Lab
uv run python scripts/run_lab_center.py
```

In another terminal:

```bash
cd Muse-Sleep-Lab/web
npm ci
npm run dev
```

The dev server opens on `http://127.0.0.1:5173` by default. During local development, Vite proxies `/api/*` and `/ws/*` to `http://localhost:8765`.

To point at another backend:

```bash
VITE_DEV_API_TARGET=http://localhost:8787 npm run dev
```

For a production build:

```bash
npm run build
npm run preview
```

## Runtime endpoints

The UI calls these backend endpoints:

- `GET /api/sessions`
- `POST /api/sessions/start`
- `POST /api/sessions/{id}/stop`
- `POST /api/sessions/{id}/assemble`
- `GET /api/sessions/{id}`
- `GET /api/sessions/{id}/artifacts/{artifactId}/download`
- `POST /api/nights/{id}/analyze`
- `POST /api/nights/{id}/merge`
- `GET /api/nights/{id}/report`
- `GET /api/nights/{id}/epoch-review?epoch=N&channel=CH`
- `POST /api/nights/{id}/review-notes`
- `GET /api/jobs`
- `GET /api/preflight`
- `WS /ws/live`

The results viewer (`viewer.html`) calls `GET /api/nights` and
`GET /api/nights/{id}/summary` when **Sync** is tapped on the Lab Center's own
origin.

When the built app is served by the backend, API and WebSocket URLs are relative to the current origin. If the UI is served separately, set `VITE_API_BASE` for fetch calls and optionally `VITE_WS_BASE` for live telemetry.

## Live frame shape

The WebSocket parser accepts several practical frame shapes. Preferred shape:

```json
{
  "sample_count": 15230,
  "sample_rate": 256,
  "battery_percent": 78,
  "contact_quality": {
    "TP9": { "state": "good", "score": 0.94 },
    "AF7": { "state": "ok", "score": 0.72 },
    "AF8": { "state": "good", "score": 0.91 },
    "TP10": { "state": "poor", "score": 0.24 }
  },
  "samples": {
    "TP9": [3.2, 4.1, 2.8],
    "AF7": [1.2, 1.8, 2.2],
    "AF8": [2.1, 1.9, 1.7],
    "TP10": [5.2, 5.0, 4.9]
  }
}
```

It also tolerates `channels`, `eeg`, array-of-sample objects, and snake_case or camelCase metadata.

## Checks and platform conventions

From `web/`, run `npm run check`, `npm test`, and `npm run build`, then install
the build with `uv run python scripts/install_web_build.py` from the repository
root. `scripts/check_all.sh` runs the same web steps with Node 23, because
Homebrew's Node 26 aborts Vite and esbuild here.

Prefer native platform features over hand-built equivalents, following the
Modern Web Guidance guides (`npx -y modern-web-guidance@latest search "<topic>"`):

- Native `<dialog>` opened with `showModal()` for confirmations, `<progress>`
  for progress, `<details>` for disclosure. No `confirm()`/`alert()`.
- Expose state with ARIA (`aria-pressed`, `aria-current`, `aria-selected`) and
  style from those attributes, so the visual and accessible state cannot drift.
  Use `role="tablist"` only with real `role="tab"` children and arrow-key
  support, as in the Lab Center section tabs.
- Size the report iframe from its content with `ResizeObserver`, not timers.
- `tsconfig.json` includes the ES2023 lib; use `toSorted()` and friends instead
  of copy-then-mutate.

To look for legacy patterns, run `npx -y modern-web-guidance@latest legacy-scan .`
in `web/`. It currently reports 0 findings. It covers only the roughly 20% of
guides that have deterministic rules, so it does not replace review.
