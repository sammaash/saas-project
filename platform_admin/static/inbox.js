// Samma Chats: live updates, composer and panels. Progressive enhancement: the page works
// without it (every action is a normal form post) and nothing here changes a sending rule.
//
// Live feel: every 3 s while the tab is visible (backing off to 10 s when nothing has changed
// for a while, and back to 3 s on any change, return to the tab or user activity) it asks the
// fragment endpoint for what changed. It sends the ETag it last saw (If-None-Match) and the hashes
// of the regions it shows (X-Inbox-Have). Nothing changed: 304, nothing is rendered or sent. Else
// the answer holds only the changed regions (chat list, open conversation, header), swapped in
// place, keeping the scroll position and whatever is typed in the composer. Scrolled up? A "New
// messages" button appears instead of jumping. A 401/403, a redirect or an answer that is not the
// fragment means the session ended: polling stops and the session banner appears; the next action
// asks to log in as before. Without JavaScript every action is a normal page load.
(function () {
  "use strict";
  var root = document.getElementById("chats");
  if (!root) return;
  var INTERVAL = 3000;
  var MAX_INTERVAL = 10000;
  var QUIET_POLLS = 10; // unchanged polls (~30 s) before backing off
  var quiet = 0;
  var timer = null;
  var stopped = false;
  var busyFetch = false;
  var etag = root.getAttribute("data-etag");
  var fragmentUrl = root.getAttribute("data-fragment-url");
  var have = parseHave(root.getAttribute("data-regions"));
  var log = document.getElementById("msg-log");
  var newBtn = document.getElementById("new-msgs");
  var params = new URLSearchParams(window.location.search);
  var pagedBack = !!params.get("before");

  function parseHave(text) {
    var out = {};
    (text || "").split(",").forEach(function (part) { var kv = part.split("="); if (kv[1]) out[kv[0]] = kv[1]; });
    return out;
  }
  // Rows and messages carry data-k (a hash of their markup). The answer sends only the ones the
  // browser lacks; <i data-same> stands for one it already holds. Returns null when a held item is
  // missing (then everything is asked for again), false when nothing changed, true after a change.
  function merge(cur, fresh) {
    var held = {}, next = [], same = true;
    Array.prototype.forEach.call(cur.children, function (el) {
      var k = el.getAttribute("data-k");
      (held[k] = held[k] || []).push(el);
    });
    var kids = Array.prototype.slice.call(fresh.children);
    for (var i = 0; i < kids.length; i++) {
      var el = kids[i], node = el.hasAttribute("data-same") ? (held[el.getAttribute("data-k")] || []).shift() : document.importNode(el, true);
      if (!node) return null;
      if (cur.children[i] !== node) same = false;
      next.push(node);
    }
    if (same && next.length === cur.children.length) return false;
    cur.replaceChildren.apply(cur, next);
    return true;
  }
  function heldKeys() {
    var out = [];
    [document.getElementById("thread-list"), log].forEach(function (box) {
      if (box) Array.prototype.forEach.call(box.children, function (el) { if (el.getAttribute("data-k")) out.push(el.getAttribute("data-k")); });
    });
    return out.length > 400 ? "" : out.join(",");
  }
  function atBottom(el) { return el.scrollHeight - el.scrollTop - el.clientHeight < 80; }
  function toBottom() { if (log) log.scrollTop = log.scrollHeight; }

  /* ---- First paint ------------------------------------------------------------ */
  if (log && !pagedBack) toBottom();
  if (newBtn) {
    newBtn.addEventListener("click", function () { toBottom(); newBtn.hidden = true; });
  }
  if (log) {
    log.addEventListener("scroll", function () { if (newBtn && atBottom(log)) newBtn.hidden = true; });
  }

  /* ---- Keyboard height: keep the composer above the on-screen keyboard -------- */
  if (window.visualViewport) {
    var setHeight = function () {
      document.documentElement.style.setProperty("--vvh", window.visualViewport.height + "px");
      if (log && document.activeElement && document.activeElement.id === "composer-input") toBottom();
    };
    window.visualViewport.addEventListener("resize", setHeight);
    setHeight();
  }

  /* ---- Composer: Enter sends, Shift+Enter adds a line; the box grows ---------- */
  var input = document.getElementById("composer-input");
  function grow() {
    if (!input || input.disabled) return;
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 144) + "px";
  }
  function onComposerKey(event) {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    var box = event.target;
    if (box.value.trim() === "" || !box.form) return;
    if (box.form.requestSubmit) box.form.requestSubmit(); else box.form.submit();
  }
  if (input && !input.disabled) {
    input.addEventListener("input", grow);
    input.addEventListener("keydown", onComposerKey);
    grow();
  }

  /* ---- Info panel --------------------------------------------------------------- */
  var panel = document.getElementById("info-panel");
  function setInfo(open) {
    if (!panel) return;
    panel.hidden = !open;
    document.querySelectorAll("[data-info-toggle]").forEach(function (b) { b.setAttribute("aria-expanded", open ? "true" : "false"); });
    if (open) { var close = panel.querySelector("[data-info-close]"); if (close) close.focus(); }
  }
  root.addEventListener("click", function (event) {
    var toggle = event.target.closest("[data-info-toggle]");
    if (toggle) { setInfo(panel ? panel.hidden : false); if (panel && panel.hidden) toggle.focus(); return; }
    if (event.target.closest("[data-info-close]")) {
      setInfo(false);
      var opener = document.querySelector("[data-info-toggle]");
      if (opener) opener.focus();
      return;
    }
    var reply = event.target.closest("[data-focus-composer]");
    if (reply) {   // "Reply" on an attention card: put the cursor in the reply box (T1104)
      var box = document.getElementById("composer-input");
      if (box && !box.disabled) { event.preventDefault(); box.focus(); box.scrollIntoView({ block: "nearest" }); }
      return;
    }
    var copy = event.target.closest("[data-copy]");
    if (copy && navigator.clipboard) {
      navigator.clipboard.writeText(copy.getAttribute("data-copy")).then(function () {
        var label = copy.querySelector("span");
        if (label) { label.textContent = "Copied"; window.setTimeout(function () { label.textContent = "Copy"; }, 1800); }
      }).catch(function () { /* the number stays visible to copy by hand */ });
    }
  });

  /* ---- Shortcuts: "/" search, Esc closes the panel, Alt+Up/Down moves between chats ---- */
  document.addEventListener("keydown", function (event) {
    var tag = (event.target.tagName || "").toLowerCase();
    var typing = tag === "input" || tag === "textarea" || tag === "select" || event.target.isContentEditable;
    if (event.key === "/" && !typing && !event.ctrlKey && !event.metaKey && !event.altKey) {
      var search = document.getElementById("chat-search");
      if (search) { event.preventDefault(); search.focus(); }
    } else if (event.key === "Escape" && panel && !panel.hidden) {
      setInfo(false);
    } else if (event.altKey && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
      var links = Array.prototype.slice.call(document.querySelectorAll("#thread-list a.chat-row"));
      var at = links.findIndex(function (a) { return a.getAttribute("aria-current") === "true"; });
      var next = links[at + (event.key === "ArrowDown" ? 1 : -1)] || (at < 0 ? links[0] : null);
      if (next) { event.preventDefault(); window.location.href = next.href; }
    }
  });

  /* ---- Live updates --------------------------------------------------------------- */
  function sessionEnded() {
    stopped = true;
    var banner = document.getElementById("session-ended");
    if (banner) banner.hidden = false;
  }

  function setBadges(count) {
    var n = parseInt(count, 10) || 0;
    document.querySelectorAll("[data-unread-badge]").forEach(function (badge) {
      badge.textContent = "";
      badge.hidden = n <= 0;
      if (n <= 0) return;
      badge.appendChild(document.createTextNode(n > 99 ? "99+" : String(n)));
      var sr = document.createElement("span");
      sr.className = "sr-only";
      sr.textContent = " unread";
      badge.appendChild(sr);
    });
  }

  function swap(fresh) {
    var skipped = [], lost = false;
    // Chat list: replace the rows, keep the list's scroll position.
    var scroller = document.getElementById("thread-scroll");
    var keep = scroller ? scroller.scrollTop : 0;
    // Whole-region replacement where the element type or classes can change (empty -> list).
    var curList = document.getElementById("thread-list"), newList = fresh.getElementById("thread-list");
    if (curList && newList && curList.tagName === "UL" && newList.tagName === "UL") {
      // The answer never carries message previews of chats: rows keep the preview already on screen.
      var previews = {};
      curList.querySelectorAll("[data-thread-id]").forEach(function (a) {
        var p = a.querySelector(".thread-preview");
        if (p) previews[a.getAttribute("data-thread-id")] = p.innerHTML;
      });
      var merged = merge(curList, newList);
      if (merged === null) lost = true;
      else curList.querySelectorAll("[data-thread-id]").forEach(function (a) {
        var p = a.querySelector(".thread-preview"), old = previews[a.getAttribute("data-thread-id")];
        if (p && !p.textContent && old) p.innerHTML = old;
      });
    } else if (curList && newList && curList.outerHTML !== newList.outerHTML) curList.replaceWith(document.importNode(newList, true));
    var count = document.getElementById("chat-count"), freshCount = fresh.getElementById("chat-count");
    if (count && freshCount && count.innerHTML !== freshCount.innerHTML) count.innerHTML = freshCount.innerHTML;
    var slot = document.getElementById("archived-slot"), freshSlot = fresh.getElementById("archived-slot");
    if (slot && freshSlot && slot.innerHTML !== freshSlot.innerHTML) slot.innerHTML = freshSlot.innerHTML;
    var chips = document.querySelector(".chips"), freshChips = fresh.querySelector(".chips");
    if (chips && freshChips && chips.innerHTML !== freshChips.innerHTML) chips.innerHTML = freshChips.innerHTML;
    if (scroller) scroller.scrollTop = keep;

    // Header + state banner: not while a confirmation (Resume AI) is open.
    var top = document.getElementById("conv-top"), freshTop = fresh.getElementById("conv-top");
    if (top && freshTop && top.innerHTML !== freshTop.innerHTML && !top.querySelector("details[open]")) {
      top.innerHTML = freshTop.innerHTML;
    } else if (top && freshTop) { skipped.push("top"); } // kept as is now: ask for it again next time

    var items = document.getElementById("info-items"), freshItems = fresh.getElementById("info-items");
    if (items && freshItems) items.innerHTML = freshItems.innerHTML;

    // Conversation: swap the messages, then restore the reading position.
    var freshLog = fresh.getElementById("msg-log");
    if (log && freshLog && !pagedBack) {
      var wasBottom = atBottom(log), before = log.scrollTop;
      var seen = {};
      log.querySelectorAll("[data-mid]").forEach(function (el) { seen[el.getAttribute("data-mid")] = true; });
      var arrived = false;
      freshLog.querySelectorAll("[data-mid]").forEach(function (el) { if (!seen[el.getAttribute("data-mid")]) arrived = true; });
      // Swap quietly (a screen reader must not re-read the whole chat), then announce only the news.
      log.setAttribute("aria-live", "off");
      var changed = merge(log, freshLog);
      window.setTimeout(function () { log.setAttribute("aria-live", "polite"); }, 50);
      if (changed === null) lost = true;
      if (changed) {
        var note = document.getElementById("live-announce");
        if (arrived && note) { note.textContent = ""; window.setTimeout(function () { note.textContent = "New message"; }, 100); }
        if (wasBottom) { toBottom(); } else { log.scrollTop = before; if (arrived && newBtn) newBtn.hidden = false; }
      }
    }
    // Conversation placeholder (no messages yet -> select a chat) and composer / 24-hour bar.
    var ph = document.getElementById("conv-placeholder"), freshPh = fresh.getElementById("conv-placeholder");
    if (ph && freshPh && ph.outerHTML !== freshPh.outerHTML) ph.replaceWith(document.importNode(freshPh, true));
    var zone = document.getElementById("composer-zone"), freshZone = fresh.getElementById("composer-zone");
    // Same kind (e.g. an open composer): keep it, so typing is never lost. A different kind
    // (template bar <-> composer, sending on/off) is replaced whole.
    if (zone && freshZone && zone.getAttribute("data-kind") !== freshZone.getAttribute("data-kind")) {
      var fresher = document.importNode(freshZone, true);
      zone.replaceWith(fresher);
      input = document.getElementById("composer-input");
      if (input && !input.disabled) { input.addEventListener("input", grow); input.addEventListener("keydown", onComposerKey); grow(); }
    }
    setBadges(fresh.getElementById("inbox-fragment").getAttribute("data-unread"));
    if (lost) skipped = null;
    return skipped;
  }

  function nextDelay() { return quiet >= QUIET_POLLS ? MAX_INTERVAL : INTERVAL; }
  function schedule() {
    if (stopped) return;
    window.clearTimeout(timer);
    timer = window.setTimeout(function () { poll(); schedule(); }, nextDelay());
  }
  function wake() { quiet = 0; schedule(); }

  function pollUrl() {
    var url = new URL(fragmentUrl, window.location.href);
    params.forEach(function (value, key) { if (key !== "c") url.searchParams.set(key, value); }); // filters, page, ?before=
    return url.pathname + url.search;
  }

  function apply(html) {
    var doc = new DOMParser().parseFromString(html, "text/html");
    var frag = doc.getElementById("inbox-fragment");
    if (!frag) { sessionEnded(); return; } // the sign-in page or anything else that is not the fragment
    quiet = 0;
    etag = frag.getAttribute("data-etag");
    var skipped = swap(doc);
    // A change was applied: let the live notice check at once (it throttles itself, T1104).
    if (window.SammaAttention) window.SammaAttention.ping();
    have = parseHave(frag.getAttribute("data-regions"));
    if (!skipped) { have = {}; etag = ""; return; } // a held item went missing: ask for everything next time
    skipped.forEach(function (name) { delete have[name]; });
  }

  function poll() {
    if (stopped || document.hidden || busyFetch) return;
    busyFetch = true;
    var sent = Object.keys(have).map(function (name) { return name + "=" + have[name]; }).join(",");
    fetch(pollUrl(), { credentials: "same-origin", headers: { Accept: "text/html", "If-None-Match": '"' + etag + '"', "X-Inbox-Have": sent, "X-Inbox-Keys": heldKeys() } })
      .then(function (response) {
        if (response.status === 401 || response.status === 403) { sessionEnded(); return null; }
        if (response.status === 304) { quiet += 1; return null; }
        var type = response.headers.get("content-type") || "";
        if (response.redirected || type.indexOf("html") < 0) { if (response.ok) sessionEnded(); return null; }
        return response.ok ? response.text() : null;
      })
      .then(function (html) { if (html) apply(html); })
      .catch(function () { /* transient network error: try again next tick */ })
      .then(function () { busyFetch = false; });
  }

  schedule();
  document.addEventListener("visibilitychange", function () { if (!document.hidden) { poll(); wake(); } });
  ["keydown", "pointerdown"].forEach(function (name) {
    document.addEventListener(name, function () { if (quiet) wake(); }, { passive: true });
  });
})();
