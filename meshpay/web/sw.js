const cacheName = 'meshpay-app-v1';
const files = [
  './', './index.html', './app.css', './app.js', './protocol.js', './app.webmanifest',
  './icon-192.png', './icon-512.png', './vendor/jsQR.js',
];
const allowed = new Set(files.map(file => new URL(file, self.registration.scope).href));

self.addEventListener('install', event => {
  event.waitUntil(caches.open(cacheName).then(cache => cache.addAll(files)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(key => key.startsWith('meshpay-app-') && key !== cacheName).map(key => caches.delete(key)),
  )).then(() => self.clients.claim()));
});

self.addEventListener('fetch', event => {
  if (event.request.method !== 'GET') return;
  const url = new URL(event.request.url);
  if (!allowed.has(url.href.split('?')[0])) return;
  event.respondWith(caches.open(cacheName).then(async cache => {
    const cached = await cache.match(url.href.split('?')[0]);
    return cached || fetch(event.request);
  }));
});
