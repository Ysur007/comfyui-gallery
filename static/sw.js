/* sorrel 图库 service worker.
   Network-first app shell only. Authenticated API / image responses are
   never intercepted or cached: api/, thumb/, preview/, img/, s/ paths,
   non-GET requests and cross-origin requests all go straight to network.
   Registered with a relative URL ('sw.js'), so the scope follows the
   deployment path: /gallery/ under nginx, / at a root domain. */
const CACHE = 'sorrel-gallery-shell-v6';
const SHELL = ['./', 'index.html', 'manifest.webmanifest',
               'icon-192.png', 'icon-512.png', 'apple-touch-icon.png'];
const SHELL_PATHS = new Set(['', 'index.html', 'manifest.webmanifest',
                             'icon-192.png', 'icon-512.png', 'apple-touch-icon.png']);
const EXCLUDED_PREFIXES = ['api/', 'thumb/', 'preview/', 'img/', 's/'];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE)
      .then(cache => cache.addAll(SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const req = event.request;
  if (req.method !== 'GET') return;                       // pass through
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;        // pass through
  const scopePath = new URL(self.registration.scope).pathname;
  if (!url.pathname.startsWith(scopePath)) return;        // outside scope
  const rel = url.pathname.slice(scopePath.length);
  if (EXCLUDED_PREFIXES.some(p => rel.startsWith(p))) return;  // never cache

  const isNav = req.mode === 'navigate';
  if (!isNav && !SHELL_PATHS.has(rel)) return;            // not shell: pass through

  // network-first; refresh the cached shell on success, fall back to it offline
  const key = new URL(rel === '' ? './' : rel, self.registration.scope).href;
  event.respondWith(
    fetch(req).then(res => {
      if (res.ok) {
        const copy = res.clone();
        caches.open(CACHE).then(cache => cache.put(isNav ? new URL('./', self.registration.scope).href : key, copy));
      }
      return res;
    }).catch(() =>
      caches.match(isNav ? './' : key, {ignoreSearch: true})
        .then(hit => hit || caches.match('./'))
    )
  );
});
