// Samma live notice (T1104): pop-up, optional sound and the number in the tab title, on every
// business dashboard page. Progressive enhancement: nothing here changes what a page shows without it.
//
// It asks ONE light endpoint (GET .../attention/live): a small JSON answer with the number of chats that
// need the business and their open items, or 304 when nothing changed since the ETag it sends. The
// periodic check runs every 30 s whether the tab is visible or hidden, on whatever page is open. The
// Chats page may ask once more (throttled to every 5 s) right after its own live refresh applied a
// change. A 401/403, a redirect or an answer that is not JSON means the session ended: the check stops
// and never starts again on this page.
//
// No spam: one notice per event key and device (the keys already announced are kept in localStorage, so a
// reload or a second tab stays quiet), none for the first answer after the page opened (the items that
// existed before), none for the chat that is open and visible, at most 3 pop-ups at once ("and N more").
// Every value from a customer or the catalogue goes in with textContent. Message text never reaches here.
(function () {
  "use strict";
  var host = document.getElementById("attn-live");
  if (!host) return;
  var URL_LIVE = host.getAttribute("data-url");
  var TENANT = host.getAttribute("data-tenant") || "";
  var NEEDS_URL = host.getAttribute("data-needs-url") || "";
  var INTERVAL = 30000;   // the periodic check: never more often than this
  var MIN_GAP = 5000;     // a requested check (ping) is throttled to this
  var MAX_TOASTS = 3;
  var TOAST_MS = 12000;
  var MAX_SEEN = 300;

  var zone = host.querySelector(".attn-toasts");
  var muteBtn = host.querySelector("[data-attn-mute]");
  var stopped = false, busy = false, timer = null;
  var etag = "", first = true, lastAt = 0;
  var toasts = [];        // {key, el, timer}
  var overflow = 0;
  var moreEl = null;
  var baseTitle = String(document.title || "Samma").replace(/^\(\d+\)\s+/, "");
  var activated = false;  // a click or key press happened: only then may a sound play

  // ---- Per-device memory (localStorage; every access may throw in private modes) ---------------
  function load(name, fallback) {
    try {
      var raw = window.localStorage.getItem(name);
      return raw === null || raw === undefined ? fallback : JSON.parse(raw);
    } catch (e) { return fallback; }
  }
  function save(name, value) {
    try { window.localStorage.setItem(name, JSON.stringify(value)); } catch (e) { /* not kept */ }
  }
  var SEEN_KEY = "samma.attn.seen." + TENANT;
  var MUTE_KEY = "samma.attn.muted";
  var muted = load(MUTE_KEY, false) === true;

  // ---- Pure decision: which items deserve a notice -------------------------------------------
  // seen: keys already announced (array). items: [{key, conversation_id, ...}]. ctx: {first, openChat, visible}.
  // Returns {notify: [items], seen: [keys]}. First answer: everything present is marked seen, none announced.
  function decide(seen, items, ctx) {
    var known = {}, next = (seen || []).slice(), notify = [];
    next.forEach(function (k) { known[k] = true; });
    (items || []).forEach(function (item) {
      var key = item && item.key;
      if (typeof key !== "string" || !key || known[key]) return;
      known[key] = true;
      next.push(key);
      if (ctx.first) return;                                            // existed before the page opened
      if (ctx.visible && ctx.openChat && item.conversation_id === ctx.openChat) return; // the chat being read
      notify.push(item);
    });
    if (next.length > MAX_SEEN) next = next.slice(next.length - MAX_SEEN);
    return { notify: notify, seen: next };
  }

  function openChatId() {
    var chats = document.getElementById("chats");
    return chats ? (chats.getAttribute("data-open-chat") || "") : "";
  }
  function isVisible() { return !document.hidden; }

  // ---- Tab title -----------------------------------------------------------------------------
  function setTitle(count) {
    var n = parseInt(count, 10) || 0;
    document.title = n > 0 ? "(" + (n > 99 ? "99+" : n) + ") " + baseTitle : baseTitle;
  }

  // ---- Sound: a short tone, never an error --------------------------------------------------
  var audio = null;
  function beep() {
    if (muted || !activated) return;   // before the first click browsers block sound: stay quiet
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      audio = audio || new Ctx();
      if (audio.state === "suspended" && audio.resume) { var p = audio.resume(); if (p && p.catch) p.catch(function () {}); }
      var osc = audio.createOscillator(), gain = audio.createGain(), t = audio.currentTime;
      osc.type = "sine";
      osc.frequency.value = 880;
      gain.gain.setValueAtTime(0.0001, t);
      gain.gain.exponentialRampToValueAtTime(0.15, t + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.25);
      osc.connect(gain);
      gain.connect(audio.destination);
      osc.start(t);
      osc.stop(t + 0.28);
    } catch (e) { /* blocked or unsupported: silence is fine */ }
  }

  // ---- Pop-ups -------------------------------------------------------------------------------
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function removeToast(entry) {
    if (entry.timer) window.clearTimeout(entry.timer);
    if (entry.el.parentNode) entry.el.parentNode.removeChild(entry.el);
    toasts = toasts.filter(function (t) { return t !== entry; });
    fill();
  }
  function renderMore() {
    if (!zone) return;
    if (overflow > 0) {
      if (!moreEl) {
        moreEl = el("p", "attn-more");
        var link = el("a", "", "");
        link.setAttribute("href", NEEDS_URL || "#");
        moreEl.appendChild(link);
        zone.appendChild(moreEl);
      }
      moreEl.firstChild.textContent = "and " + overflow + " more";
    } else if (moreEl) {
      if (moreEl.parentNode) moreEl.parentNode.removeChild(moreEl);
      moreEl = null;
    }
  }
  var waiting = [];
  function show(item) {
    var box = el("div", "attn-toast");
    var link = el("a", "attn-toast-link");
    link.setAttribute("href", String(item.url || "#"));
    link.appendChild(el("strong", "attn-toast-name", String(item.name || "Customer")));
    link.appendChild(el("span", "attn-toast-text", String(item.text || item.label || "Needs your attention")));
    var close = el("button", "attn-toast-close", "\u00d7");
    close.setAttribute("type", "button");
    close.setAttribute("aria-label", "Dismiss this notice");
    box.appendChild(link);
    box.appendChild(close);
    var entry = { key: item.key, el: box, timer: null };
    close.addEventListener("click", function () { removeToast(entry); });
    entry.timer = window.setTimeout(function () { removeToast(entry); }, TOAST_MS);
    if (moreEl && moreEl.parentNode) zone.insertBefore(box, moreEl); else zone.appendChild(box);
    toasts.push(entry);
  }
  function fill() {
    while (toasts.length < MAX_TOASTS && waiting.length) show(waiting.shift());
    overflow = waiting.length;
    renderMore();
  }
  function announce(items) {
    if (!zone || !items.length) return;
    items.forEach(function (item) { waiting.push(item); });
    fill();
    beep();
  }

  // ---- The check -----------------------------------------------------------------------------
  function ended() {
    stopped = true;
    window.clearTimeout(timer);
  }
  function apply(data) {
    if (!data || typeof data !== "object" || !Array.isArray(data.items)) return;
    setTitle(data.count);
    var result = decide(load(SEEN_KEY, []), data.items, {
      first: first, openChat: openChatId(), visible: isVisible()
    });
    first = false;
    save(SEEN_KEY, result.seen);
    announce(result.notify);
  }
  function check() {
    if (stopped || busy) return;
    busy = true;
    lastAt = Date.now();
    var headers = { Accept: "application/json" };
    if (etag) headers["If-None-Match"] = etag;
    var chat = openChatId();
    var url = URL_LIVE + (chat ? (URL_LIVE.indexOf("?") < 0 ? "?" : "&") + "c=" + encodeURIComponent(chat) : "");
    fetch(url, { credentials: "same-origin", headers: headers })
      .then(function (response) {
        if (response.status === 304) return null;
        if (response.status === 401 || response.status === 403) { ended(); return null; }
        var type = (response.headers && response.headers.get("content-type")) || "";
        if (response.redirected || type.indexOf("json") < 0) { if (response.ok) ended(); return null; }
        if (!response.ok) return null;                         // 404 / 5xx: try again next time
        var tag = response.headers.get("ETag");
        return response.json().then(function (data) { etag = tag || ""; return data; });
      })
      .then(function (data) { if (data) apply(data); })
      .catch(function () { /* transient network error: the next tick tries again */ })
      .then(function () { busy = false; });
  }
  function schedule() {
    if (stopped) return;
    window.clearTimeout(timer);
    timer = window.setTimeout(function () { check(); schedule(); }, INTERVAL);
  }
  // A requested check (the Chats page after its own refresh, a tab brought back): throttled.
  function ping() {
    if (stopped || Date.now() - lastAt < MIN_GAP) return;
    check();
  }

  // ---- Mute button ---------------------------------------------------------------------------
  function paintMute() {
    if (!muteBtn) return;
    muteBtn.setAttribute("aria-pressed", muted ? "true" : "false");
    muteBtn.textContent = muted ? "Sound off" : "Sound on";
    muteBtn.setAttribute("title", muted ? "Turn the notice sound on" : "Mute the notice sound");
  }
  if (muteBtn) {
    muteBtn.addEventListener("click", function () {
      muted = !muted;
      save(MUTE_KEY, muted);
      paintMute();
      if (!muted) { activated = true; beep(); }
    });
    paintMute();
  }
  function unlock() { activated = true; }
  ["pointerdown", "keydown"].forEach(function (name) {
    document.addEventListener(name, unlock, { passive: true, once: true });
  });
  if (window.navigator && window.navigator.userActivation && window.navigator.userActivation.hasBeenActive) activated = true;
  document.addEventListener("visibilitychange", function () { if (!document.hidden) ping(); });

  window.SammaAttention = { decide: decide, ping: ping };
  check();
  schedule();
})();
