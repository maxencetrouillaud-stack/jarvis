// Milo mobile : coquille hors-ligne seulement. Jamais l'API, jamais le jeton.
const CACHE = "milo-mobile-1.9.11";
const SHELL = ["/milo/mobile/", "/milo/mobile/manifest.webmanifest", "/milo/mobile/icon.svg"];
self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== CACHE).map((k) => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.pathname.startsWith("/milo/orders") || url.pathname === "/milo/health") return;
  e.respondWith(fetch(e.request).then((r) => {
    if (SHELL.includes(url.pathname)) {
      const copy = r.clone();
      caches.open(CACHE).then((c) => c.put(e.request, copy));
    }
    return r;
  }).catch(() => caches.match(e.request)));
});
