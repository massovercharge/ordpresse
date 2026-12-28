/* Minimal, safe Service Worker for Den Danske Ordpresse PWA.
 * NEVER caches /api/, /login, /logout, /opds, or HTML navigation requests.
 * Caches ONLY static shell assets under /static/ with network-first strategy.
 */
const CACHE_NAME = 'ordpresse-shell-v1';

self.addEventListener('install', (event) => {
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(
                keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))
            )
        ).then(() => self.clients.claim())
    );
});

self.addEventListener('fetch', (event) => {
    const req = event.request;
    if (req.method !== 'GET') return;

    const url = new URL(req.url);
    if (url.origin !== self.location.origin) return;

    const path = url.pathname;
    if (
        path.startsWith('/api/') ||
        path.startsWith('/opds') ||
        path === '/login' ||
        path === '/logout' ||
        path === '/health' ||
        req.mode === 'navigate'
    ) {
        return;
    }

    if (!path.startsWith('/static/')) return;

    event.respondWith(
        fetch(req)
            .then((resp) => {
                if (resp && resp.status === 200 && resp.type === 'basic') {
                    const copy = resp.clone();
                    caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {});
                }
                return resp;
            })
            .catch(() => caches.match(req))
    );
});
