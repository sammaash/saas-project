// Runs platform_admin/static/push.js in a stub page and reports which requests it made when a page
// opens (tests/test_web_push_t1105.py). No network, no browser.
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const scenario = process.argv[2];
const source = fs.readFileSync(path.join(__dirname, "..", "..", "platform_admin", "static", "push.js"), "utf8");
const sub = { endpoint: "https://fcm.googleapis.com/fcm/send/fake-now",
  toJSON() { return { endpoint: this.endpoint, keys: { p256dh: "fake-p", auth: "fake-a" } }; } };
const store = {};
const posts = [];
let asked = 0;

function openPage(member, { subscription = sub, ok = true } = {}) {
  const attrs = { "data-member": member, "data-tenant": "T", "data-release-url": "/release",
    "data-subscribe-url": "/subscribe", "data-forget-url": "/forget" };
  const window = {
    isSecureContext: true, PushManager: function () {}, atob, setTimeout, clearTimeout,
    Notification: { permission: "granted", requestPermission() { asked += 1; return Promise.resolve("granted"); } },
    localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; },
      removeItem: (k) => { delete store[k]; } },
    fetch: (url, options) => {
      posts.push({ member, url, body: JSON.parse(options.body), csrf: options.headers["X-CSRF-Token"] });
      return Promise.resolve({ ok, status: ok ? 200 : 503, json: () => Promise.resolve({}) });
    },
  };
  const registration = { pushManager: { getSubscription: () => Promise.resolve(subscription) } };
  vm.runInContext(source, vm.createContext({
    window, Notification: window.Notification, URL, Promise, JSON, location: { href: "https://samma.example.test/" },
    navigator: { userAgent: "test", serviceWorker: { ready: Promise.resolve(registration), addEventListener() {} } },
    document: { addEventListener() {}, querySelector: () => ({ value: "token" }),
      getElementById: (id) => (id === "push-signout" ? { getAttribute: (n) => attrs[n] || null } : null) },
  }));
  return new Promise((resolve) => setTimeout(resolve, 20));
}

(async () => {
  if (scenario === "change") {                    // A settled, then B opens two pages, then A comes back
    await openPage("A"); await openPage("A"); await openPage("B"); await openPage("B"); await openPage("A");
  } else if (scenario === "retry") {              // a failed request is tried again on the next page
    await openPage("B", { ok: false }); await openPage("B"); await openPage("B");
  } else if (scenario === "none") {               // no subscription in this browser: nothing to stop
    await openPage("B", { subscription: null });
  } else if (scenario === "renewed") {            // the browser renewed A's subscription, then B opens a page
    store["samma.push.member"] = "A";
    store["samma.push.endpoint.T.A"] = "https://fcm.googleapis.com/fcm/send/fake-old";
    await openPage("B"); await openPage("A");
  }
  console.log(JSON.stringify({ posts, asked }));
})().catch((error) => { console.error(error); process.exit(1); });
