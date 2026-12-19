// Offline shell for the results viewer.
// App files: stale-while-revalidate. /api/*, /ws/*, /recordings/*: network only,
// so results never sit in the HTTP cache; they live in IndexedDB once imported.
const CACHE = 'sleep-viewer-v2';
const SHELL = ['./viewer.html', './viewer.webmanifest', './viewer-icon-180.png'];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  const privatePath = /^\/(api|ws|recordings)\//.test(url.pathname);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin || privatePath) {
    return;
  }
  event.respondWith(
    caches.open(CACHE).then(async (cache) => {
      const cached = await cache.match(event.request, { ignoreSearch: true });
      const network = fetch(event.request)
        .then((response) => {
          if (response.ok) {
            cache.put(event.request, response.clone());
          }
          return response;
        })
        .catch(() => cached);
      return cached || network;
    })
  );
});
