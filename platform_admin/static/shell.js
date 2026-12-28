/* Samma app shell: navigation drawer, collapsible sidebar, phone-friendly tables, busy submit
 * buttons and service-worker updates. Progressive enhancement only: every page works without it.
 * Loaded with `defer` from _layout.html (CSP script-src 'self': no inline scripts).
 */
(function () {
  "use strict";

  var root = document.documentElement;
  var STORE_KEY = "samma.sidebar";
  var DESKTOP = window.matchMedia("(min-width: 1024px)");
  // Chat workspace (business portal): "More" is a panel beside the rail at every width.
  var WORKSPACE = document.body.classList.contains("has-rail");

  function store(value) {
    try {
      if (value === null) { window.localStorage.removeItem(STORE_KEY); } else { window.localStorage.setItem(STORE_KEY, value); }
    } catch (e) { /* private mode: not remembered */ }
  }
  function stored() {
    try { return window.localStorage.getItem(STORE_KEY); } catch (e) { return null; }
  }

  /* ---- Collapsible sidebar (desktop) -------------------------------------------- */
  function setCollapsed(collapsed) {
    root.classList.toggle("nav-collapsed", collapsed);
    document.querySelectorAll("[data-nav-collapse]").forEach(function (btn) {
      btn.setAttribute("aria-pressed", collapsed ? "true" : "false");
      var label = collapsed ? "Expand menu" : "Collapse menu";
      btn.setAttribute("aria-label", label);
      btn.setAttribute("title", label);
    });
  }

  /* ---- Drawer (tablet and phone) ------------------------------------------------- */
  var sidebar = document.getElementById("sidebar");
  var backdrop = document.querySelector(".nav-backdrop");
  var lastFocus = null;

  function focusables() {
    return Array.prototype.filter.call(
      sidebar.querySelectorAll("a[href], button:not([disabled]), input:not([type=hidden]), select, textarea, [tabindex]:not([tabindex='-1'])"),
      function (el) { return el.offsetParent !== null; });
  }
  function setOpeners(open) {
    document.querySelectorAll("[data-nav-open]").forEach(function (btn) {
      btn.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }
  function openDrawer(trigger) {
    if (!sidebar || (DESKTOP.matches && !WORKSPACE)) { return; }
    lastFocus = trigger || document.activeElement;
    root.classList.add("nav-open");
    if (backdrop) { backdrop.hidden = false; }
    sidebar.setAttribute("role", "dialog");
    sidebar.setAttribute("aria-modal", "true");
    setOpeners(true);
    var items = focusables();
    (sidebar.querySelector(".nav-link.active") || items[0] || sidebar).focus();
  }
  function closeDrawer(restoreFocus) {
    if (!root.classList.contains("nav-open")) { return; }
    root.classList.remove("nav-open");
    if (backdrop) { backdrop.hidden = true; }
    sidebar.removeAttribute("role");
    sidebar.removeAttribute("aria-modal");
    setOpeners(false);
    if (restoreFocus !== false && lastFocus && lastFocus.focus) { lastFocus.focus(); }
  }

  /* ---- Phone tables: label every cell with its column heading -------------------- */
  function labelTables() {
    document.querySelectorAll("main table").forEach(function (table) {
      // Wide tables scroll inside their own box on tablets, never the whole page.
      var parent = table.parentElement;
      if (parent && !parent.classList.contains("table-scroll") && !parent.classList.contains("table-wrap")) {
        var wrap = document.createElement("div");
        wrap.className = "table-wrap";
        parent.insertBefore(wrap, table);
        wrap.appendChild(table);
      }
      if (table.classList.contains("keep-table") || table.closest(".menu-builder-table, .keep-table")) { return; }
      // The heading row: the <thead>'s first row, or (older markup) a first row of only <th>.
      var headRow = table.tHead && table.tHead.rows.length ? table.tHead.rows[0] : null;
      if (!headRow && table.rows.length) {
        var first = table.rows[0];
        var allTh = first.cells.length > 1 && Array.prototype.every.call(first.cells, function (c) { return c.tagName === "TH"; });
        if (allTh) { headRow = first; first.classList.add("head-row"); }
      }
      if (!headRow) { return; }
      var labels = Array.prototype.map.call(headRow.cells, function (th) {
        return (th.textContent || "").replace(/\s+/g, " ").trim();
      });
      Array.prototype.forEach.call(table.tBodies, function (body) {
        Array.prototype.forEach.call(body.rows, function (row) {
          if (row === headRow) { return; }
          var col = 0;
          Array.prototype.forEach.call(row.cells, function (cell) {
            if (!cell.hasAttribute("data-label")) {
              // A cell spanning every column ("No quotations yet.") gets no label.
              var full = (cell.colSpan || 1) >= labels.length && labels.length > 1;
              cell.setAttribute("data-label", full ? "" : (labels[col] || ""));
              if (full) { cell.classList.add("full-row"); }
            }
            // On a phone the first cell is the row's title, and a cell holding only a dash is left out.
            var text = (cell.textContent || "").trim();
            if (col === 0 && cell.getAttribute("data-label") && text && !cell.querySelector("input, select, textarea, button")) {
              cell.classList.add("row-title");
            } else if ((text === "\u2014" || text === "\u2013") && !cell.querySelector("a, button, input, select, textarea")) {
              cell.classList.add("no-value");
            }
            col += cell.colSpan || 1;
          });
        });
      });
      table.classList.add("cards");
    });
  }

  /* ---- Filters: folded on a phone, always open where there is room --------------- */
  function openWideFilters() {
    if (!window.matchMedia("(min-width: 640px)").matches) { return; }
    document.querySelectorAll("details[data-wide-open]").forEach(function (el) { el.open = true; el.classList.add("is-wide"); });
  }

  /* ---- Busy submit buttons: prevent double submits -------------------------------- */
  function markBusy(event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement) || form.hasAttribute("data-no-busy") || form.target) { return; }
    var button = event.submitter || form.querySelector("button[type=submit], button:not([type])");
    if (!button || button.form !== form) { return; }
    // After the browser has read the form (so the button's name/value is still sent).
    window.setTimeout(function () {
      if (event.defaultPrevented) { return; }
      button.setAttribute("aria-busy", "true");
      button.disabled = true;
      if (!/\/(pdf|download|export)\b/.test(form.action || "")) { depart(null); }
      // Downloads (PDFs) do not navigate away: give the button back after a while.
      window.setTimeout(function () { button.disabled = false; button.removeAttribute("aria-busy"); }, 8000);
    }, 0);
  }
  window.addEventListener("pageshow", function () {
    arrived();
    document.querySelectorAll("button[aria-busy='true']").forEach(function (b) { b.disabled = false; b.removeAttribute("aria-busy"); });
  });

  /* ---- Instant feedback: a loading bar, and the tapped tab lit, until the next page arrives ---- */
  var leaving = null;
  function arrived() {
    window.clearTimeout(leaving);
    root.classList.remove("is-leaving");
    document.querySelectorAll(".is-next").forEach(function (el) { el.classList.remove("is-next"); });
  }
  function depart(link) {
    arrived();
    root.classList.add("is-leaving");
    if (link) { link.classList.add("is-next"); }
    leaving = window.setTimeout(arrived, 15000);   // never left on screen if the page does not change
  }
  function opensPage(event, link) {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) { return false; }
    if ((link.target && link.target !== "_self") || link.hasAttribute("download")) { return false; }
    if (link.origin !== window.location.origin || /\/(pdf|download|export)\b|[?&]download=/.test(link.href)) { return false; }
    // The same page with a #part only scrolls.
    return !(link.hash && link.href.split("#")[0] === window.location.href.split("#")[0]);
  }
  function onLink(event) {
    var link = event.target.closest && event.target.closest("a[href]");
    if (!link || !opensPage(event, link)) { return; }
    window.setTimeout(function () { if (!event.defaultPrevented) { depart(link); } }, 0);
  }

  /* ---- Service worker + update prompt --------------------------------------------- */
  function registerServiceWorker() {
    var url = document.body.getAttribute("data-sw");
    if (!url || !("serviceWorker" in navigator) || !window.isSecureContext) { return; }
    var banner = document.getElementById("update-banner");
    var reloading = false;
    function offer(worker) {
      if (!banner || !worker || !navigator.serviceWorker.controller) { return; }
      banner.hidden = false;
      var button = banner.querySelector("[data-update-reload]");
      button.onclick = function () {
        reloading = true;
        button.disabled = true;
        worker.postMessage("SKIP_WAITING");
      };
    }
    navigator.serviceWorker.addEventListener("controllerchange", function () {
      if (reloading) { window.location.reload(); }
    });
    navigator.serviceWorker.register(url, { scope: "/" }).then(function (reg) {
      if (reg.waiting) { offer(reg.waiting); }
      reg.addEventListener("updatefound", function () {
        var worker = reg.installing;
        if (!worker) { return; }
        worker.addEventListener("statechange", function () {
          if (worker.state === "installed") { offer(worker); }
        });
      });
    }).catch(function () { /* the app works without it */ });
  }

  /* ---- Wire up -------------------------------------------------------------------- */
  function init() {
    setCollapsed(stored() === "collapsed");
    document.addEventListener("click", function (event) {
      var target = event.target.closest("[data-nav-open], [data-nav-close], [data-nav-collapse]");
      if (!target) { return; }
      if (target.hasAttribute("data-nav-open")) {
        if (root.classList.contains("nav-open")) { closeDrawer(); } else { openDrawer(target); }
      } else if (target.hasAttribute("data-nav-close")) {
        closeDrawer();
      } else {
        var collapsed = !root.classList.contains("nav-collapsed");
        setCollapsed(collapsed);
        store(collapsed ? "collapsed" : null);
      }
    });
    document.addEventListener("keydown", function (event) {
      if (!root.classList.contains("nav-open")) { return; }
      if (event.key === "Escape") { event.preventDefault(); closeDrawer(); return; }
      if (event.key !== "Tab") { return; }
      var items = focusables();
      if (!items.length) { return; }
      var first = items[0], last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    });
    var onChange = function () { if (DESKTOP.matches && !WORKSPACE) { closeDrawer(false); } };
    if (DESKTOP.addEventListener) { DESKTOP.addEventListener("change", onChange); } else if (DESKTOP.addListener) { DESKTOP.addListener(onChange); }
    document.addEventListener("submit", markBusy);
    document.addEventListener("click", onLink);
    // Account menu (details in the rail): close on an outside click or Escape.
    document.addEventListener("click", function (event) {
      document.querySelectorAll("details.user-menu[open]").forEach(function (menu) {
        if (!menu.contains(event.target)) { menu.removeAttribute("open"); }
      });
    });
    document.addEventListener("keydown", function (event) {
      if (event.key !== "Escape") { return; }
      document.querySelectorAll("details.user-menu[open]").forEach(function (menu) {
        menu.removeAttribute("open");
        var summary = menu.querySelector("summary");
        if (summary) { summary.focus(); }
      });
    });
    openWideFilters();
    labelTables();
    registerServiceWorker();
  }

  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", init); } else { init(); }
}());
