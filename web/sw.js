/**
 * Server-Monitor PWA Service Worker
 * - /api/*: Strictly Network-Only with cache: 'no-store' (never cached in SW)
 * - HTML Navigation: Network-First with offline shell fallback
 * - Static assets (CSS/JS/Icons): Stale-While-Revalidate
 */

const CACHE_VERSION = 'v1.2.1';
const SHELL_CACHE = `sm-shell-${CACHE_VERSION}`;

const PRECACHE_URLS = [
  '/',
  '/server',
  '/agents',
  '/settings',
  '/kiosk',
  '/css/themes.css?v=1',
  '/css/app.css?v=2',
  '/css/kiosk.css?v=2',
  '/manifest.webmanifest',
  '/icons/favicon.svg',
  '/icons/icon-192.png',
  '/icons/icon-512.png',
  '/icons/apple-touch-icon.png',
];

self.addEventListener('install', (event) => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(SHELL_CACHE).then(async (cache) => {
      for (const url of PRECACHE_URLS) {
        try {
          await cache.add(url);
        } catch {
          // Ignore individual precache error
        }
      }
    })
  );
});

self.addEventListener('activate', (event) => {
  const allowed = new Set([SHELL_CACHE]);
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.map((k) => (!allowed.has(k) ? caches.delete(k) : null))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // 1. API: Never cache /api/* in Service Worker; always fetch fresh with no-store
  if (url.pathname.startsWith('/api/')) {
    event.respondWith(fetch(new Request(request, { cache: 'no-store' })));
    return;
  }

  // 2. HTML Navigation: Network-First
  if (
    request.mode === 'navigate' ||
    ['/', '/server', '/agents', '/settings', '/kiosk'].includes(url.pathname)
  ) {
    event.respondWith(
      (async () => {
        const cache = await caches.open(SHELL_CACHE);
        try {
          const netResp = await fetch(request);
          if (netResp && netResp.ok) {
            cache.put(request, netResp.clone());
          }
          return netResp;
        } catch {
          return (
            (await cache.match(request)) ||
            (await cache.match('/')) ||
            new Response('Offline', { status: 503 })
          );
        }
      })()
    );
    return;
  }

  // 3. CSS & JS Assets: Network-First so UI updates never stay stale in cache
  if (url.pathname.startsWith('/css/') || url.pathname.startsWith('/js/')) {
    event.respondWith(
      (async () => {
        const cache = await caches.open(SHELL_CACHE);
        try {
          const netResp = await fetch(new Request(request, { cache: 'no-cache' }));
          if (netResp && netResp.ok) {
            cache.put(request, netResp.clone());
          }
          return netResp;
        } catch {
          return (await cache.match(request)) || new Response('', { status: 504 });
        }
      })()
    );
    return;
  }

  // 4. Other Static Assets (icons/manifest): Stale-While-Revalidate
  event.respondWith(
    (async () => {
      const cache = await caches.open(SHELL_CACHE);
      const cached = await cache.match(request);
      const netPromise = fetch(request)
        .then((resp) => {
          if (resp && resp.ok) cache.put(request, resp.clone());
          return resp;
        })
        .catch(() => null);
      return cached || (await netPromise) || new Response('', { status: 504 });
    })()
  );
});
