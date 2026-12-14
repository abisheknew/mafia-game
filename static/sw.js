// Service worker, served from /sw.js so its scope is the whole site.
// It deliberately caches nothing: game pages must always come from the server so a
// returning player is routed to their current screen. Old caches from earlier versions
// are removed on activation.
// It also receives Web Push messages for the host ("Doctor is done") and shows them as
// system notifications, which buzz the phone even when it is locked or in another app.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('push', (event) => {
  let d = {};
  try { d = event.data ? event.data.json() : {}; } catch (e) { d = { body: event.data && event.data.text() }; }
  const title = d.title || 'Night action done';
  // iOS revokes the subscription if a push does not show a notification, so always show one.
  event.waitUntil(self.registration.showNotification(title, {
    body: d.body || '',
    tag: d.tag || undefined,
    icon: '/static/mafia_bg_pic.jpg',
    badge: '/static/mafia_bg_pic.jpg',
    vibrate: [200, 120, 200],
    data: { url: d.url || '/' },
  }));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = new URL((event.notification.data && event.notification.data.url) || '/', self.location.origin).href;
  event.waitUntil((async () => {
    const all = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const c of all) {
      if (c.url === url && 'focus' in c) return c.focus();
    }
    for (const c of all) {
      if ('navigate' in c && 'focus' in c) { try { await c.navigate(url); } catch (e) { } return c.focus(); }
    }
    if (self.clients.openWindow) return self.clients.openWindow(url);
  })());
});

self.addEventListener('pushsubscriptionchange', () => {
  // The host page re-sends its subscription on every load, which repairs this.
});
