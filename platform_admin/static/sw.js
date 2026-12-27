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

/* ---- Phone notifications (T1105) -------------------------------------------------------------
 * Web Push. Nothing here touches the caching rules above or the "new version" banner.
 *
 * A push carries {v, tenant, device, chat, title, body, tag} encrypted by the Web Push standard. It
 * never carries message text, a full phone number, an address, a price or an amount.
 *
 * Choices made (documented in docs/INBOX.md):
 *  1. Business open and visible: if a VISIBLE window of the SAME business exists, the step 1 pop-up
 *     already tells the member, so no notice is left on screen. But Chrome and Safari require every push
 *     to show a notification (Safari revokes the subscription after a few silent pushes), so the worker
 *     still calls showNotification() with a silent, generic one and closes it at once. The window is
 *     asked to check for news (message "samma-push").
 *  2. Signed out, or another member signed in on this browser, or the device was removed: before showing
 *     the content, the worker asks the site (GET .../push/check, with the cookie) whether this device is
 *     still the signed-in member's. If not, only the same silent, generic, immediately closed notice is
 *     shown: no content ever reaches the screen.
 *  3. Tapping opens a chat path BUILT FROM TWO IDS (never an address from the payload).
 */
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

function chatPath(tenant, chat) {
  // Only a same-site path made from ids; anything else gives "" (the caller then opens the app root).
  if (typeof tenant !== "string" || !UUID_RE.test(tenant)) { return ""; }
  if (typeof chat !== "string" || !chat) { return "/t/" + tenant + "/inbox?view=needs_you"; }
  if (!UUID_RE.test(chat)) { return ""; }
  return "/t/" + tenant + "/inbox/" + chat;
}

function readPush(event) {
  let data = null;
  try { data = event.data ? event.data.json() : null; } catch (e) { data = null; }
  if (!data || typeof data !== "object") { return null; }
  const text = (value, limit) => (typeof value === "string" ? value.replace(/\s+/g, " ").trim().slice(0, limit) : "");
  const tenant = typeof data.tenant === "string" && UUID_RE.test(data.tenant) ? data.tenant : "";
  const device = typeof data.device === "string" && UUID_RE.test(data.device) ? data.device : "";
  const chat = typeof data.chat === "string" && UUID_RE.test(data.chat) ? data.chat : "";
  if (!tenant) { return null; }
  return { tenant, device, chat, title: text(data.title, 80) || "Samma", body: text(data.body, 160),
           tag: text(data.tag, 80) || "samma" };
}

function belongsToMember(push) {
  // Network only, never cached. A redirect (signed out), a 403 or any failure means "not this member".
  if (!push.device) { return Promise.resolve(false); }
  const url = "/t/" + push.tenant + "/push/check?d=" + encodeURIComponent(push.device);
  return fetch(url, { credentials: "same-origin", redirect: "manual", cache: "no-store" })
    .then((response) => response.ok, () => false);
}

function visibleWindowOf(push) {
  return self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((list) => {
    const prefix = "/t/" + push.tenant + "/";
    const visible = list.filter((client) => {
      try { return client.visibilityState === "visible" && new URL(client.url).pathname.startsWith(prefix); }
      catch (e) { return false; }
    });
    return visible;
  });
}

function showAndClose(tag) {
  // Meets the browser rule that a push shows a notification, without leaving anything on screen.
  return self.registration.showNotification("Samma", { tag: "samma-quiet-" + tag, silent: true, renotify: false })
    .then(() => new Promise((resolve) => setTimeout(resolve, 300)))
    .then(() => self.registration.getNotifications({ tag: "samma-quiet-" + tag }))
    .then((list) => list.forEach((n) => n.close()));
}

self.addEventListener("push", (event) => {
  const push = readPush(event);
  if (!push) { event.waitUntil(showAndClose("unknown")); return; }
  event.waitUntil(
    Promise.all([belongsToMember(push), visibleWindowOf(push)]).then(([mine, visible]) => {
      if (!mine) { return showAndClose("other"); }
      if (visible.length) {
        visible.forEach((client) => client.postMessage({ type: "samma-push" }));
        return showAndClose("open");
      }
      return self.registration.showNotification(push.title, {
        body: push.body, tag: push.tag, renotify: true, icon: "/static/icons/icon-192.png",
        data: { tenant: push.tenant, chat: push.chat }
      });
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const info = event.notification.data || {};
  const path = chatPath(info.tenant, info.chat);
  if (!path) { return; }
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((list) => {
      const same = list.filter((client) => {
        try { return new URL(client.url).origin === self.location.origin; } catch (e) { return false; }
      });
      if (!same.length) { return self.clients.openWindow(path); }
      const target = same.find((client) => client.visibilityState === "visible") || same[0];
      return target.focus().then((focused) => {
        const client = focused || target;
        // Navigate the focused window; if the browser refuses, ask the page (push.js accepts only a chat path).
        const ask = () => { client.postMessage({ type: "samma-open", path }); };
        return client.navigate ? client.navigate(path).catch(ask) : (ask(), undefined);
      });
    })
  );
});

self.addEventListener("pushsubscriptionchange", (event) => {
  // The browser dropped or renewed the subscription: subscribe again with the same options and tell
  // the open windows, which move the old subscription on the server (they hold the CSRF token).
  const options = (event.oldSubscription && event.oldSubscription.options) || null;
  if (!options) { return; }
  event.waitUntil(
    self.registration.pushManager.subscribe({
      userVisibleOnly: true, applicationServerKey: options.applicationServerKey
    }).then(() => self.clients.matchAll({ type: "window", includeUncontrolled: true }))
      .then((list) => list.forEach((client) => client.postMessage({ type: "samma-push-renewed" })))
      .catch(() => undefined)
  );
});
