// On-device storage for imported results. Nothing here leaves the browser.
// iOS may evict storage for sites that are not installed; installed home-screen
// apps get more durable storage, and we request persistence where supported.

import { isValidSummary, type ResultsSummary } from './summary';

const DB_NAME = 'muse-sleep-results';
const STORE = 'summaries';

function openDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DB_NAME, 1);
    request.onupgradeneeded = () => request.result.createObjectStore(STORE);
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function done(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}

export async function loadSummaries(): Promise<ResultsSummary[]> {
  const db = await openDb();
  const tx = db.transaction(STORE, 'readonly');
  const request = tx.objectStore(STORE).getAll();
  await done(tx);
  // Drop anything an older viewer stored that this version cannot render safely.
  return sortNewestFirst((request.result as unknown[]).filter(isValidSummary));
}

/** Upsert by night id, so re-importing a newer export replaces older analysis. */
export async function saveSummaries(items: ResultsSummary[]): Promise<void> {
  const db = await openDb();
  const tx = db.transaction(STORE, 'readwrite');
  for (const item of items) {
    tx.objectStore(STORE).put(item, item.night.id);
  }
  await done(tx);
  await navigator.storage?.persist?.().catch(() => false);
}

export async function clearSummaries(): Promise<void> {
  const db = await openDb();
  const tx = db.transaction(STORE, 'readwrite');
  tx.objectStore(STORE).clear();
  await done(tx);
}

export function sortNewestFirst(items: ResultsSummary[]): ResultsSummary[] {
  return items.toSorted((a, b) => (b.night.started_at ?? '').localeCompare(a.night.started_at ?? ''));
}
