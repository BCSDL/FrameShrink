const scopePath = new URL(self.registration.scope).pathname;
const prefix = "frameshrink-local-" + scopePath + ":";
const cacheName = prefix + "__BUILD__";
const files = __ASSETS__.map(file => new URL(file, self.registration.scope).href);
const external = new Map(Object.entries(__EXTERNAL__).map(([key,value]) => [new URL(key,self.registration.scope).href,value]));
self.addEventListener("install", event => {
  event.waitUntil((async () => {
    const cache = await caches.open(cacheName);
    await cache.addAll(files.filter(url => !external.has(url)));
    for (const [url,file] of external) {
      // Reuse the pinned engine across app upgrades if the digest matches.
      let candidate = await caches.match(url);
      let installed = false;
      for (const upstream of [null,...file.urls]) {
        try {
          if (upstream) candidate = await fetch(upstream, {credentials:"omit",referrerPolicy:"no-referrer"});
          if (!candidate?.ok) continue;
          const data = await candidate.arrayBuffer();
          const hash = new Uint8Array(await crypto.subtle.digest("SHA-256",data));
          if (Array.from(hash,n=>n.toString(16).padStart(2,"0")).join("") !== file.sha256) continue;
          await cache.put(url,new Response(data,{headers:{"Content-Type":file.type}}));
          installed = true; break;
        } catch {}
      }
      if (!installed) throw new Error("编辑引擎下载或校验失败");
    }
    // Wait for all tabs using the previous engine to close before switching.
  })());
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
