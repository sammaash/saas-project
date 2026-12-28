// Runs platform_admin/static/sw.js in a stub service-worker scope and reports what the push,
// notificationclick handlers did (tests/test_web_push_t1105.py). No network, no browser.
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const scenario = process.argv[2];
const TENANT = "11111111-1111-4111-8111-111111111111";
const CHAT = "33333333-3333-4333-8333-333333333333";
const DEVICE = "44444444-4444-4444-8444-444444444444";
const REF = "0123456789abcdef0123456789abcdef";
const ORIGIN = "https://samma.example.test";

const source = fs.readFileSync(path.join(__dirname, "..", "..", "platform_admin", "static", "sw.js"), "utf8")
  .split("__BUILD_ID__").join("test").split("__PRECACHE__").join("[]").split("__OFFLINE_URL__").join("/offline");

const log = { shown: [], texts: [], closed: 0, opened: [], navigated: [], messages: [], focused: false, checked: [], auth: [], tag: null };
const handlers = {};
const makeClient = (url, visible) => ({
  url, visibilityState: visible ? "visible" : "hidden",
  focus() { log.focused = true; return Promise.resolve(this); },
  navigate(p) { log.navigated.push(p); return Promise.resolve(this); },
  postMessage(m) { log.messages.push(m.type); },
});
let clients = [];
const scope = {
  location: { origin: ORIGIN },
  addEventListener(type, fn) { handlers[type] = fn; },
  clients: {
    matchAll: () => Promise.resolve(clients),
    openWindow(p) { log.opened.push(p); return Promise.resolve(null); },
    claim: () => Promise.resolve(),
  },
  registration: {
    showNotification(title, options) {
      const quiet = options && options.silent === true && title === "Samma";
      log.shown.push(quiet ? "quiet" : "real");
      log.texts.push(title + " " + ((options && options.body) || ""));
      if (!quiet) { log.tag = options.tag; }
      return Promise.resolve();
    },
    getNotifications: () => Promise.resolve([{ close() { log.closed += 1; } }]),
    pushManager: { subscribe: () => Promise.resolve({}),
      getSubscription: () => Promise.resolve({ toJSON: () => ({ keys: { auth: "fake-auth" } }) }) },
  },
  skipWaiting() {},
};
scope.self = scope;
const context = vm.createContext({
  self: scope, URL, Promise, setTimeout: (fn, ms) => setTimeout(fn, Math.min(ms, 5)), console, JSON, encodeURIComponent, Request: function () {},
  caches: { open: () => Promise.resolve({ addAll: () => Promise.resolve() }), keys: () => Promise.resolve([]), match: () => Promise.resolve(null) },
  fetch: (url, options) => {
    log.checked.push(String(url)); log.auth.push(options.headers["X-Push-Auth"]);
    if (scenario === "down") { return Promise.reject(new Error("offline")); }
    if (scenario === "restart" && log.checked.length === 1) { return Promise.resolve({ ok: false, status: 503 }); }
    if (scenario === "other_member") { return Promise.resolve({ ok: false, status: 403 }); }
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ title: "Cindy Bakes",
      body: "Wants a person - Fictional Amina", tag: "chat-" + CHAT, chat: CHAT }) });
  },
});
vm.runInContext(source, context);

const settle = (event) => Promise.all(event.__waits);
const payload = () => ({ v: 2, tenant: TENANT, device: DEVICE, ref: REF, count: 0 });
const pushEvent = (data) => ({ __waits: [], data: { json: () => data }, waitUntil(p) { this.__waits.push(p); } });
const clickEvent = (data) => ({ __waits: [], notification: { data, close() {} }, waitUntil(p) { this.__waits.push(p); } });

(async () => {
  const out = () => console.log(JSON.stringify({ ...log, tenant: TENANT, chat: CHAT, device: DEVICE, ref: REF }));
  if (scenario === "click") {
    clients = [];
    await settle((() => { const e = clickEvent({ tenant: TENANT, chat: CHAT }); handlers.notificationclick(e); return e; })());
    const good = log.opened.slice();
    log.opened.length = 0;
    for (const hostile of [
      { tenant: "https://evil.example.com", chat: CHAT }, { tenant: TENANT, chat: "../../x" },
      { tenant: TENANT, chat: "//evil.example.com/x" }, { url: "https://evil.example.com/", tenant: "x", chat: "y" },
      { tenant: TENANT + "/../..", chat: CHAT }, {}, null]) {
      const e = clickEvent(hostile); handlers.notificationclick(e); await settle(e);
    }
    log.hostile = log.opened.slice();
    log.opened = good;
  } else if (scenario === "focus") {
    clients = [makeClient("https://evil.example.com/t/x", true), makeClient(ORIGIN + "/t/" + TENANT + "/inbox", true)];
    const e = clickEvent({ tenant: TENANT, chat: CHAT }); handlers.notificationclick(e); await settle(e);
  } else if (scenario === "visible" || scenario === "test_visible" || scenario === "chat_open") {
    clients = [makeClient(ORIGIN + "/t/" + TENANT + "/inbox" + (scenario === "chat_open" ? "/" + CHAT : ""), true)];
    const e = pushEvent(scenario === "test_visible" ? { ...payload(), ref: "test" } : payload()); handlers.push(e); await settle(e);
  } else if (scenario === "other_member") {
    clients = [];
    const e = pushEvent(payload()); handlers.push(e); await settle(e);
  } else if (scenario === "show" || scenario === "restart" || scenario === "down") {
    clients = [makeClient(ORIGIN + "/t/" + TENANT + "/inbox", false)];
    const e = pushEvent(payload()); handlers.push(e); await settle(e);
  }
  out();
})().catch((error) => { console.error(error); process.exit(1); });
