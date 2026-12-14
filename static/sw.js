// Minimal service worker. It deliberately caches nothing: game pages must always come
// from the server so a returning player is routed to their current screen. Old caches
// from earlier versions are removed on activation.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});
