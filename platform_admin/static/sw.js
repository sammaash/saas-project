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
 * A push carries only opaque ids {v, tenant, device, ref, count}: no business name, customer, reason or
 * chat. The text is fetched from this site after the push arrived, and only for the right member.
 *
 * Choices made (documented in docs/INBOX.md):
 *  1. Business open and visible: if a VISIBLE window of the SAME business exists, the step 1 pop-up
 *     already tells the member, so no notice is left on screen. But Chrome and Safari require every push
 *     to show a notification (Safari revokes the subscription after a few silent pushes), so the worker
 *     still calls showNotification() with a silent, generic one and closes it at once. The window is
 *     asked to check for news (message "samma-push"). The test notification is the exception: it is
 *     requested from an open Samma page, so it is always shown.
 *  2. The worker asks GET .../push/notice for the text, proving it is this browser with the subscription's
 *     auth secret (a header). It works after the sign-in ended (a sign-in lasts an hour). If another
 *     member is signed in on this browser, or the device was removed, or the item was handled meanwhile,
 *     the site answers 403 with no text and only the same silent, generic, closed notice is shown.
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
  const tenant = typeof data.tenant === "string" && UUID_RE.test(data.tenant) ? data.tenant : "";
  const device = typeof data.device === "string" && UUID_RE.test(data.device) ? data.device : "";
  const ref = typeof data.ref === "string" && /^[a-z0-9]{1,64}$/.test(data.ref) ? data.ref : "";
  const count = Number.isInteger(data.count) && data.count > 0 && data.count < 1000 ? data.count : 0;
  if (!tenant || !device || !ref) { return null; }
  return { tenant, device, ref, count };
}

function readNotice(data) {
  if (!data || typeof data !== "object") { return null; }
  const text = (value, limit) => (typeof value === "string" ? value.replace(/\s+/g, " ").trim().slice(0, limit) : "");
  const body = text(data.body, 160);
  if (!body) { return null; }
  return { title: text(data.title, 80) || "Samma", body, tag: text(data.tag, 80) || "samma",
           chat: typeof data.chat === "string" && UUID_RE.test(data.chat) ? data.chat : "" };
}

const NOTICE_WAITS = [1000, 3000]; // a site that did not answer (a restart, a weak signal) is asked again

function fetchNotice(push, auth, attempt) {
  // Network only, never cached. 200 = the text for this device; 403 = show nothing of it.
  const url = "/t/" + push.tenant + "/push/notice?d=" + push.device + "&n=" + push.ref + "&c=" + push.count;
  const again = () => {
    if (attempt >= NOTICE_WAITS.length) { return null; }
    return new Promise((resolve) => setTimeout(resolve, NOTICE_WAITS[attempt]))
      .then(() => fetchNotice(push, auth, attempt + 1));
  };
  return fetch(url, { credentials: "same-origin", redirect: "manual", cache: "no-store", headers: { "X-Push-Auth": auth } })
    .then((response) => {
      if (response.ok) { return response.json().then(readNotice, () => null); }
      return response.status >= 500 ? again() : null;
    }, again);
}

function noticeFor(push) {
  return self.registration.pushManager.getSubscription().then((sub) => {
    const keys = sub ? (sub.toJSON().keys || {}) : {};
    return keys.auth ? fetchNotice(push, keys.auth, 0) : null;
  }).catch(() => null);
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
    Promise.all([noticeFor(push), visibleWindowOf(push)]).then(([notice, visible]) => {
      if (!notice) { return showAndClose("other"); }
      // The test is pressed with Samma open, so it is always shown: hiding it would look like a failure.
      if (visible.length && push.ref !== "test") {
        visible.forEach((client) => client.postMessage({ type: "samma-push" }));
        return showAndClose("open");
      }
      return self.registration.showNotification(notice.title, {
        body: notice.body, tag: notice.tag, renotify: true, icon: "/static/icons/icon-192.png",
        data: { tenant: push.tenant, chat: notice.chat }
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
