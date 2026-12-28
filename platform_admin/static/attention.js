// Samma attention count (T1104): "(N)" in the tab title on every business dashboard page. It draws nothing on
// the page: no pop-ups and no sound (phone notifications tell the team, static/sw.js).
//
// It asks ONE light endpoint (GET .../attention/live) every 30 s: JSON, or 304 when nothing changed since the
// ETag it sends. The Chats page may ask once more (at most every 5 s) after its own refresh applied a change.
// A 401/403, a redirect or an answer that is not JSON means the session ended: the check stops for good.
(function () {
  "use strict";
  var host = document.getElementById("attn-live");
  if (!host) return;
  var URL_LIVE = host.getAttribute("data-url");
  var INTERVAL = 30000;   // the periodic check: never more often than this
  var MIN_GAP = 5000;     // a requested check (ping) is throttled to this
  var stopped = false, busy = false, timer = null, etag = "", lastAt = 0;
  var baseTitle = String(document.title || "Samma").replace(/^\(\d+\)\s+/, "");

  function setTitle(count) {
    var n = parseInt(count, 10) || 0;
    document.title = n > 0 ? "(" + (n > 99 ? "99+" : n) + ") " + baseTitle : baseTitle;
  }
  function ended() {
    stopped = true;
    window.clearTimeout(timer);
  }
  function check() {
    if (stopped || busy) return;
    busy = true;
    lastAt = Date.now();
    var headers = { Accept: "application/json" };
    if (etag) headers["If-None-Match"] = etag;
    fetch(URL_LIVE, { credentials: "same-origin", headers: headers })
      .then(function (response) {
        if (response.status === 304) return null;
        if (response.status === 401 || response.status === 403) { ended(); return null; }
        var type = (response.headers && response.headers.get("content-type")) || "";
        if (response.redirected || type.indexOf("json") < 0) { if (response.ok) ended(); return null; }
        if (!response.ok) return null;                         // 404 / 5xx: try again next time
        var tag = response.headers.get("ETag");
        return response.json().then(function (data) { etag = tag || ""; return data; });
      })
      .then(function (data) { if (data && typeof data === "object") setTitle(data.count); })
      .catch(function () { /* transient network error: the next tick tries again */ })
      .then(function () { busy = false; });
  }
  function schedule() {
    if (stopped) return;
    window.clearTimeout(timer);
    timer = window.setTimeout(function () { check(); schedule(); }, INTERVAL);
  }
  function ping() {
    if (stopped || Date.now() - lastAt < MIN_GAP) return;
    check();
  }
  document.addEventListener("visibilitychange", function () { if (!document.hidden) ping(); });

  window.SammaAttention = { ping: ping };
  check();
  schedule();
})();
