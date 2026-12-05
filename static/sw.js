// Service worker: shows ride alerts pushed by the server, even with the phone locked.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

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
