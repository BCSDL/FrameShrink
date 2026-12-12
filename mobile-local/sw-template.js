const scopePath = new URL(self.registration.scope).pathname;
const prefix = "frameshrink-local-" + scopePath + ":";
const cacheName = prefix + "__BUILD__";
const files = __ASSETS__.map(file => new URL(file, self.registration.scope).href);
self.addEventListener("install", event => {
  event.waitUntil(caches.open(cacheName).then(cache => cache.addAll(files)));
});
self.addEventListener("activate", event => {
  event.waitUntil((async () => {
    for (const name of await caches.keys()) {
      if (name.startsWith(prefix) && name !== cacheName) await caches.delete(name);
    }
    await self.clients.claim();
  })());
});
self.addEventListener("fetch", event => {
  if (event.request.method !== "GET") return;
  let url = event.request.url;
  if (url === self.registration.scope) url = new URL("index.html", url).href;
  if (files.includes(url)) event.respondWith(caches.open(cacheName).then(async cache => (await cache.match(url)) || fetch(event.request)));
});
