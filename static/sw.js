// Service worker: push notifications, plus offline copies of the app and its last data (no signal underground).
const CACHE = 'transit-v1';
const SHELL = ['/', '/manifest.json', '/icon-192.png?v=4', '/apple-touch-icon.png?v=4'];
const SKIP = /^\/api\/(auth|places|push)/;               // sign-in, type-ahead and push keys are never served stale
const ANY_QUERY = /^\/api\/(stations\/nearby|any\/candidates)$/;  // keep only the latest, whatever the position

self.addEventListener('install', e => {
  self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).catch(() => {}));
});
self.addEventListener('activate', e => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k !== CACHE) await caches.delete(k);
  await self.clients.claim();
})()));

self.addEventListener('fetch', e => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== 'GET') return;
  if (url.origin === location.origin) {
    if (req.mode === 'navigate' || url.pathname === '/') e.respondWith(netFirst(req, '/', 6000));
    else if (url.pathname.startsWith('/api/') && !SKIP.test(url.pathname))
      e.respondWith(netFirst(req, ANY_QUERY.test(url.pathname) ? url.pathname : req, url.pathname === '/api/any/plan' ? 12000 : 6000));
  } else if (url.hostname === 'unpkg.com') {
    e.respondWith(caches.match(req).then(hit => hit || fetch(req).then(res => {
      if (res.ok) { const copy = res.clone(); caches.open(CACHE).then(c => c.put(req, copy)); }
      return res;
    })));
  }
});

// Live response if it comes within `ms`; otherwise (or with no network) the saved copy, marked x-cached-at.
async function netFirst(req, key, ms) {
  const cache = await caches.open(CACHE);
  const net = fetch(req).then(async res => {
    if (res.ok) {
      const h = new Headers(res.headers); h.set('x-cached-at', String(Math.floor(Date.now() / 1000)));
      await cache.put(key, new Response(await res.clone().blob(), { status: 200, headers: h }));
      trim(cache);
    }
    return res;
  });
  net.catch(() => {});
  try {
    const first = await Promise.race([net, new Promise(r => setTimeout(r, ms, 'slow'))]);
    if (first !== 'slow') return first;
    return (await cache.match(key)) || await net;   // slow network: saved copy now, live one still gets saved
  } catch (err) {
    const hit = await cache.match(key);
    if (hit) return hit;
    throw err;
  }
}
async function trim(cache) {
  const keys = (await cache.keys()).filter(k => new URL(k.url).pathname.startsWith('/api/'));
  for (const k of keys.slice(0, Math.max(0, keys.length - 80))) await cache.delete(k);
}

self.addEventListener('push', event => {
  let d = { title: 'Transit', body: '' };
  try { d = event.data.json(); } catch (e) { if (event.data) d.body = event.data.text(); }
  event.waitUntil(self.registration.showNotification(d.title, {
    body: d.body,
    tag: 'ride',            // replaces the previous ride alert instead of stacking
    renotify: true,         // but still buzzes
    requireInteraction: true,
    vibrate: [300, 120, 300, 120, 300],
    icon: '/icon-192.png?v=4',
    badge: '/icon-192.png?v=4',
  }));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  event.waitUntil((async () => {
    const all = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const c of all) { if ('focus' in c) return c.focus(); }
    return self.clients.openWindow('/');
  })());
});
