/* Samma service worker.
 *
 * Caches ONLY fingerprinted static files (CSS, JS, icons) and the generic offline page.
 * Pages, API responses, PDFs and sign-in responses always go to the network and are never
 * stored, so no business or customer data is ever kept on the device by this worker.
 * The server fills in __BUILD_ID__, __PRECACHE__ and __OFFLINE_URL__.
 */
"use strict";

const BUILD_ID = "__BUILD_ID__";
const CACHE = "samma-static-" + BUILD_ID;
const PRECACHE = __PRECACHE__;
const OFFLINE_URL = "__OFFLINE_URL__";

self.addEventListener("install", (event) => {
  // Wait for the page to ask (Reload button) before taking over: no surprise reloads mid-task.
  event.waitUntil(
    caches.open(CACHE).then((cache) =>
      cache.addAll(PRECACHE.map((url) => new Request(url, { cache: "reload", credentials: "omit" }))))
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((key) => key.startsWith("samma-") && key !== CACHE).map((key) => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("message", (event) => {
  if (event.data === "SKIP_WAITING") {
    self.skipWaiting();
  }
});

function isStatic(url) {
  return url.pathname.startsWith("/static/");
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") {
    return; // never touch form posts
  }
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) {
    return;
  }
  if (request.mode === "navigate") {
    // Network only. The offline page is used when the network is unreachable, never a stored page.
    event.respondWith(fetch(request).catch(() => caches.match(OFFLINE_URL)));
    return;
  }
  if (!isStatic(url)) {
    return; // API calls, PDFs, polling, manifest: plain network
  }
  if (url.searchParams.has("v")) {
    // Fingerprinted asset: the URL changes whenever the file changes, so cache-first is safe.
    event.respondWith(
      caches.open(CACHE).then((cache) => cache.match(request).then((hit) => hit || fetch(request).then((response) => {
        if (response.ok) {
          cache.put(request, response.clone());
        }
        return response;
      })))
    );
    return;
  }
  // Unversioned static file: network first, cached copy only when offline.
  event.respondWith(fetch(request).catch(() => caches.match(request)));
});
