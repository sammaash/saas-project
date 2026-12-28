// Phone notifications (T1105, step 2): the "Notifications on this device" card, and the small pieces
// every business page needs (sign-out on a device, renewing a subscription the browser changed).
//
// Rules this file keeps:
//  * The browser permission is asked ONLY after the member presses "Turn on", never on page load.
//  * Everything a customer wrote is irrelevant here: this script never sees message text.
//  * The push endpoint and keys go only to this site's own routes (POST, with the CSRF header). They
//    are never written into the page, never logged, and stored on the device only as the endpoint
//    string in localStorage (so a renewed subscription can replace the old one).
//  * Progressive enhancement: without JavaScript the card explains that it is needed; nothing else
//    on any page depends on this file.
(function () {
  "use strict";

  var CHAT_PATH = /^\/t\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\/inbox\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

  var out = document.getElementById("push-signout");
  var member = (out && out.getAttribute("data-member")) || "";
  var MEMBER_KEY = "samma.push.member";   // the member this browser's subscription was last settled for

  function byId(id) { return document.getElementById(id); }
  function show(el, on) { if (el) { el.hidden = !on; } }
  function supported() {
    return "serviceWorker" in navigator && "PushManager" in window && "Notification" in window &&
      window.isSecureContext;
  }
  function isIos() { return /iphone|ipad|ipod/i.test(navigator.userAgent || ""); }
  function isStandalone() {
    return window.navigator.standalone === true ||
      (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches);
  }
  function b64ToBytes(text) {
    var pad = "=".repeat((4 - (text.length % 4)) % 4);
    var raw = window.atob((text + pad).replace(/-/g, "+").replace(/_/g, "/"));
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) { out[i] = raw.charCodeAt(i); }
    return out;
  }
  // Remembered per member AND business: one member's old endpoint must never renew for another member.
  function memory(tenant, value) { return stored("samma.push.endpoint." + tenant + "." + member, value); }
  function stored(key, value) {
    try {
      if (value === undefined) { return window.localStorage.getItem(key) || ""; }
      if (value === null) { window.localStorage.removeItem(key); } else { window.localStorage.setItem(key, value); }
    } catch (e) { /* private mode: nothing is remembered */ }
    return "";
  }
  // The token every page already carries in its sign-out form (masked, new on every render).
  function pageToken() {
    var field = document.querySelector('input[name="csrf_token"]');
    return field ? field.value : "";
  }
  function post(url, csrf, body, keepalive) {
    return window.fetch(url, {
      method: "POST", credentials: "same-origin", keepalive: !!keepalive, redirect: "manual",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf, "Accept": "application/json" },
      body: JSON.stringify(body)
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        return { ok: response.ok, status: response.status, data: data };
      });
    });
  }
  function currentSubscription() {
    return navigator.serviceWorker.ready.then(function (reg) {
      return reg.pushManager.getSubscription().then(function (sub) { return { reg: reg, sub: sub }; });
    });
  }

  // ---- Sign-out on this device: turn this member's notifications off here, then sign out ----------
  if (out && supported()) {
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || form.__pushDone || !/\/t\/logout$/.test(new URL(form.action, location.href).pathname)) { return; }
      event.preventDefault();
      var done = function () { form.__pushDone = true; HTMLFormElement.prototype.submit.call(form); };
      var timer = window.setTimeout(done, 2000);   // never keep the member waiting
      currentSubscription().then(function (c) {
        if (!c.sub) { return null; }
        // The server forgets the device AND the browser drops the subscription: either one alone stops
        // the notices, so a failed request cannot leave them on after signing out.
        var dropped = c.sub.unsubscribe().catch(function () { return false; });
        var forgotten = post(out.getAttribute("data-forget-url"),
          (form.querySelector('input[name="csrf_token"]') || {}).value || pageToken(),
          { endpoint: c.sub.endpoint }, true).catch(function () { return null; });
        return Promise.all([dropped, forgotten]);
      }).catch(function () { /* sign out anyway */ }).then(function () {
        window.clearTimeout(timer);
        done();
      });
    }, true);
  }

  // ---- The service worker asks an open window to go to a chat (only a same-site chat path) --------
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.addEventListener("message", function (event) {
      var data = event.data || {};
      if (data.type === "samma-open" && typeof data.path === "string" && CHAT_PATH.test(data.path)) {
        window.location.assign(data.path);
      } else if (data.type === "samma-push-renewed") {
        settled.then(resync);
      }
    });
  }

  // ---- Another member signed in on this browser ---------------------------------------------------
  // The earlier member's notices stop here at once, in every business, without waiting for the new
  // member to press "Turn on" and without turning anything on for them. One request per change of
  // member; a failure is tried again on the next page.
  function releaseOthers() {
    var url = out && out.getAttribute("data-release-url");
    if (!url || !member || !supported() || stored(MEMBER_KEY) === member) { return Promise.resolve(); }
    return currentSubscription().then(function (c) {
      if (!c.sub) { return null; }
      return post(url, pageToken(), { subscription: c.sub.toJSON() }).then(function (r) {
        if (r.ok) { stored(MEMBER_KEY, member); }
      });
    }).catch(function () { /* tried again on the next page */ });
  }
  var settled = releaseOthers();

  // ---- A browser that renewed its subscription: move the old one (same choices) ------------------
  function resync() {
    if (!out || !supported() || window.Notification.permission !== "granted") { return; }
    var tenant = out.getAttribute("data-tenant"), url = out.getAttribute("data-subscribe-url");
    var old = memory(tenant);
    if (!old || !url) { return; }
    currentSubscription().then(function (c) {
      if (!c.sub || c.sub.endpoint === old) { return; }
      return post(url, pageToken(),
        { subscription: c.sub.toJSON(), replaces: old }).then(function (r) {
        if (r.ok) { memory(tenant, c.sub.endpoint); }
      });
    }).catch(function () { /* the card shows the real state when opened */ });
  }
  settled.then(resync);

  // ---- The card ----------------------------------------------------------------------------------
  var card = byId("push-card");
  if (!card || card.getAttribute("data-ready") !== "yes") { return; }
  var csrf = card.getAttribute("data-csrf"), tenant = card.getAttribute("data-tenant");
  var urls = {
    status: card.getAttribute("data-status-url"), subscribe: card.getAttribute("data-subscribe-url"),
    choices: card.getAttribute("data-choices-url"), off: card.getAttribute("data-off-url"),
    test: card.getAttribute("data-test-url")
  };
  var els = {
    on: byId("push-on"), panel: byId("push-panel"), state: byId("push-state"), ios: byId("push-ios"),
    blocked: byId("push-blocked"), unsupported: byId("push-unsupported"), error: byId("push-error"),
    test: byId("push-test"), off: byId("push-off")
  };
  var boxes = Array.prototype.slice.call(card.querySelectorAll("[data-choice]"));
  var endpoint = "";

  function say(text) { if (els.state) { els.state.textContent = text; } }
  function fail(text) {
    if (!els.error) { return; }
    els.error.textContent = text || "";
    show(els.error, !!text);
  }
  function paint(choices) {
    boxes.forEach(function (box) {
      var name = box.getAttribute("data-choice");
      box.checked = !!choices[name];
      var label = card.querySelector('[data-choice-text="' + name + '"]');
      if (label) { label.textContent = box.checked ? "On" : "Off"; }
    });
  }
  function showOn(choices) {
    show(els.on, false); show(els.panel, true);
    paint(choices || {});
    say("Notifications are on for this device.");
  }
  function showOff() {
    show(els.panel, false);
    show(els.on, true);
  }

  function start() {
    fail("");
    if (isIos() && !isStandalone() && !("PushManager" in window)) { show(els.ios, true); return; }
    if (!supported()) { show(els.unsupported, true); return; }
    if (window.Notification.permission === "denied") { show(els.blocked, true); return; }
    showOff();   // "Turn on" is there at once; the state of this device replaces it when known
    currentSubscription().then(function (c) {
      if (!c.sub) { showOff(); return; }
      endpoint = c.sub.endpoint;
      return post(urls.status, csrf, { endpoint: endpoint }).then(function (r) {
        if (r.ok && r.data.on) { memory(tenant, endpoint); showOn(r.data.choices); } else { showOff(); }
      });
    }).catch(function () { showOff(); });
  }

  if (els.on) {
    els.on.addEventListener("click", function () {
      fail("");
      if (!supported()) { show(els.unsupported, true); return; }
      els.on.disabled = true;
      // The permission prompt appears only here, after this press.
      window.Notification.requestPermission().then(function (permission) {
        if (permission !== "granted") {
          els.on.disabled = false;
          if (permission === "denied") { show(els.blocked, true); show(els.on, false); }
          return null;
        }
        return navigator.serviceWorker.ready.then(function (reg) {
          return reg.pushManager.getSubscription().then(function (existing) {
            return existing || reg.pushManager.subscribe({
              userVisibleOnly: true, applicationServerKey: b64ToBytes(card.getAttribute("data-public-key")) });
          });
        }).then(function (sub) {
          endpoint = sub.endpoint;
          return post(urls.subscribe, csrf, { subscription: sub.toJSON(), replaces: memory(tenant) });
        }).then(function (r) {
          els.on.disabled = false;
          if (r.ok) { memory(tenant, endpoint); stored(MEMBER_KEY, member); showOn(r.data.choices); say("Notifications are on for this device. Press Send a test notification to check."); }
          else { fail(r.data.error || "Notifications could not be turned on. Please try again."); }
        });
      }).catch(function () {
        els.on.disabled = false;
        fail("Notifications could not be turned on in this browser.");
      });
    });
  }

  boxes.forEach(function (box) {
    box.addEventListener("change", function () {
      var name = box.getAttribute("data-choice"), value = box.checked, body = { endpoint: endpoint, choices: {} };
      body.choices[name] = value;
      box.disabled = true;
      post(urls.choices, csrf, body).then(function (r) {
        box.disabled = false;
        if (r.ok) { paint(r.data.choices); say("Saved."); }
        else { box.checked = !value; fail(r.data.error || "That choice could not be saved."); }
      }).catch(function () { box.disabled = false; box.checked = !value; fail("That choice could not be saved."); });
    });
  });

  if (els.test) {
    els.test.addEventListener("click", function () {
      fail(""); els.test.disabled = true; say("Sending a test notification...");
      post(urls.test, csrf, { endpoint: endpoint }).then(function (r) {
        els.test.disabled = false;
        if (r.ok) { say("Test sent. It should arrive in a few seconds."); }
        else { say("Notifications are on for this device."); fail(r.data.error || "The test could not be sent."); }
      }).catch(function () { els.test.disabled = false; fail("The test could not be sent."); });
    });
  }

  if (els.off) {
    els.off.addEventListener("click", function () {
      fail(""); els.off.disabled = true;
      post(urls.off, csrf, { endpoint: endpoint }).then(function (r) {
        els.off.disabled = false;
        if (r.ok) { memory(tenant, null); showOff(); } else { fail(r.data.error || "Could not turn off. Please try again."); }
      }).catch(function () { els.off.disabled = false; fail("Could not turn off. Please try again."); });
    });
  }

  start();
})();
