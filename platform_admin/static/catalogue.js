/* Catalogue workspace: live filtering, bulk selection, add-option rows and delete confirmation.
 * Everything here is an enhancement: without JavaScript the filters submit as a GET form and
 * every delete goes through the server's confirmation page. The server always requires
 * confirm=yes before deleting anything.
 */
(function () {
  "use strict";

  function $(selector, root) { return (root || document).querySelector(selector); }
  function $all(selector, root) { return Array.prototype.slice.call((root || document).querySelectorAll(selector)); }

  /* ---- Live filter ------------------------------------------------------------------ */
  function initFilter() {
    var form = $("[data-cw-filter]");
    if (!form) { return; }
    var q = $("[data-cw-q]", form), status = $("[data-cw-status]", form), category = $("[data-cw-category]", form);
    var count = $("[data-cw-count]"), empty = $("[data-cw-empty]");
    var products = $all("[data-cw-product]");
    var noJs = $("[data-cw-nojs]", form);
    if (noJs) { noJs.hidden = true; }

    function apply() {
      var text = (q.value || "").trim().toLowerCase();
      var wanted = status.value, cat = category.value, visible = 0;
      products.forEach(function (card) {
        var ok = (!text || card.getAttribute("data-search").indexOf(text) !== -1) &&
          (!wanted || (wanted === "shown") === (card.getAttribute("data-shown") === "1")) &&
          (!cat || card.getAttribute("data-category") === cat);
        card.hidden = !ok;
        if (ok) { visible += 1; }
      });
      if (count) { count.textContent = "Showing " + visible + " of " + products.length + " products."; }
      if (empty) { empty.hidden = visible !== 0; }
      updateBulk();
    }
    form.addEventListener("submit", function (event) { event.preventDefault(); apply(); });
    [q, status, category].forEach(function (el) {
      el.addEventListener("input", apply);
      el.addEventListener("change", apply);
    });
  }

  /* ---- Bulk selection ---------------------------------------------------------------- */
  function picks() { return $all("[data-cw-pick]"); }
  function visiblePicks() {
    return picks().filter(function (box) { return !box.closest("[data-cw-product]").hidden; });
  }
  function updateBulk() {
    var bar = $("[data-cw-bulk]");
    if (!bar) { return; }
    var chosen = picks().filter(function (box) { return box.checked; });
    var label = $("[data-cw-selected]", bar);
    label.textContent = chosen.length + " selected";
    bar.classList.toggle("has-selection", chosen.length > 0);
    $all("button[name=action]", bar).forEach(function (button) { button.disabled = chosen.length === 0; });
    var all = $("[data-cw-select-all]", bar), shown = visiblePicks();
    if (all) {
      var checked = shown.filter(function (box) { return box.checked; }).length;
      all.checked = shown.length > 0 && checked === shown.length;
      all.indeterminate = checked > 0 && checked < shown.length;
    }
  }
  function initBulk() {
    var bar = $("[data-cw-bulk]");
    if (!bar) { return; }
    bar.classList.add("is-enhanced");
    picks().forEach(function (box) { box.addEventListener("change", updateBulk); });
    var all = $("[data-cw-select-all]", bar);
    if (all) {
      all.addEventListener("change", function () {
        visiblePicks().forEach(function (box) { box.checked = all.checked; });
        updateBulk();
      });
    }
    updateBulk();
  }

  /* ---- "Add another option" rows ------------------------------------------------------ */
  var MAX_NEW = 30;
  function initAddRows() {
    $all("[data-cw-add-row]").forEach(function (button) {
      var form = button.closest("form");
      button.hidden = false;
      button.addEventListener("click", function () {
        var rows = $all("[data-cw-new-row]", form);
        if (!rows.length || rows.length >= MAX_NEW) { button.disabled = true; return; }
        var last = rows[rows.length - 1];
        var clone = last.cloneNode(true);
        var next = rows.length;
        $all("input, select", clone).forEach(function (field) {
          field.name = field.name.replace(/^new\.\d+\./, "new." + next + ".");
          if (field.tagName === "SELECT") { field.selectedIndex = 0; } else { field.value = ""; }
        });
        last.parentNode.appendChild(clone);
        var first = $("input", clone);
        if (first) { first.focus(); }
        if (rows.length + 1 >= MAX_NEW) { button.disabled = true; }
      });
    });
    var open = $("[data-cw-open-add]");
    if (open) {
      open.addEventListener("click", function () {
        var add = $("#add-product");
        if (add) { add.open = true; var name = $("input[name=name]", add); if (name) { name.focus(); } }
      });
    }
  }

  /* ---- Delete confirmation ------------------------------------------------------------ */
  function plural(n, word) { return n + " " + word + (n === 1 ? "" : "s"); }

  /* Mirrors the server rule: deleting many products at once, or every product customers can
   * see, needs the count typed. The server checks this again and asks itself if needed. */
  function guardFor(count, shownChosen) {
    var bar = $("[data-cw-bulk]");
    var shownTotal = parseInt((bar && bar.getAttribute("data-shown-total")) || "0", 10);
    var large = parseInt((bar && bar.getAttribute("data-large")) || "10", 10);
    var empties = shownTotal > 0 && shownChosen >= shownTotal;
    if (!empties && count < large) { return null; }
    return {
      count: count,
      warning: empties
        ? "This removes every product customers can see. They will see no products on WhatsApp until you add or restore some."
        : "This removes " + count + " products at once."
    };
  }

  function describe(button) {
    var kind = button.getAttribute("data-confirm");
    if (kind === "option") {
      return { title: "Delete this option?",
               body: "“" + button.getAttribute("data-name") + "” will be removed. Customers stop seeing it straight away." };
    }
    if (kind === "product") {
      var options = parseInt(button.getAttribute("data-options") || "0", 10);
      var waiting = parseInt(button.getAttribute("data-waiting") || "0", 10);
      var body = "“" + button.getAttribute("data-name") + "” and its " + plural(options, "option") + " will be removed.";
      if (waiting) { body += " " + plural(waiting, "customer") + " waiting for a back-in-stock message will not get it, even if you restore the product."; }
      return { title: "Delete this product?", body: body,
               guard: guardFor(1, button.getAttribute("data-shown") === "1" ? 1 : 0) };
    }
    var chosen = picks().filter(function (box) { return box.checked; });
    var names = chosen.slice(0, 5).map(function (box) { return box.getAttribute("data-name"); });
    var waitingTotal = chosen.reduce(function (sum, box) { return sum + parseInt(box.getAttribute("data-waiting") || "0", 10); }, 0);
    var text = names.join(", ") + (chosen.length > 5 ? " and " + (chosen.length - 5) + " more" : "") + " will be removed with all their options.";
    if (waitingTotal) { text += " " + plural(waitingTotal, "customer") + " waiting for back-in-stock messages will not get them, even if you restore the products."; }
    var shownChosen = chosen.filter(function (box) { return box.getAttribute("data-shown") === "1"; }).length;
    return { title: "Delete " + plural(chosen.length, "product") + "?", body: text,
             guard: guardFor(chosen.length, shownChosen) };
  }

  function initConfirm() {
    var dialog = $("#cw-confirm");
    if (!dialog || typeof dialog.showModal !== "function") { return; } // server page fallback
    var pending = null;
    var box = $("[data-cw-count-box]", dialog), input = $("[data-cw-count-input]", dialog);
    var okButton = $("[data-cw-dialog-ok]", dialog);
    function checkCount() {
      if (pending && pending.guard && okButton) {
        okButton.disabled = (input.value || "").trim() !== String(pending.guard.count);
      }
    }
    if (input) {
      input.addEventListener("input", checkCount);
      // Enter would otherwise "click" the first button (Cancel): confirm only on a match.
      input.addEventListener("keydown", function (event) {
        if (event.key !== "Enter") { return; }
        event.preventDefault();
        checkCount();
        if (okButton && !okButton.disabled) { dialog.close("ok"); }
      });
    }

    // Capture phase: runs before the shell's busy-button handler, which skips prevented submits.
    document.addEventListener("submit", function (event) {
      var button = event.submitter;
      if (!button || !button.hasAttribute("data-confirm")) { return; }
      event.preventDefault();
      var text = describe(button);
      $("[data-cw-dialog-title]", dialog).textContent = text.title;
      $("[data-cw-dialog-body]", dialog).textContent = text.body;
      pending = { form: event.target, button: button, guard: text.guard || null };
      dialog.returnValue = "";
      if (box && input) {
        box.hidden = !pending.guard;
        input.value = "";
        if (pending.guard) {
          $("[data-cw-count-warning]", dialog).textContent = pending.guard.warning;
          $("[data-cw-count-target]", dialog).textContent = String(pending.guard.count);
        }
      }
      if (okButton) { okButton.disabled = false; }
      checkCount();
      dialog.showModal();
      if (pending.guard && input) { input.focus(); } else if (okButton) { okButton.focus(); }
    }, true);

    dialog.addEventListener("close", function () {
      var job = pending;
      pending = null;
      if (!job) { return; }
      if (dialog.returnValue !== "ok") { job.button.focus(); return; }
      var form = job.form;
      var confirm = document.createElement("input");
      confirm.type = "hidden"; confirm.name = "confirm"; confirm.value = "yes";
      form.appendChild(confirm);
      if (job.guard) {
        var typed = document.createElement("input");
        typed.type = "hidden"; typed.name = "confirm_count"; typed.value = (input.value || "").trim();
        form.appendChild(typed);
      }
      if (job.button.name) {
        var chosen = document.createElement("input");
        chosen.type = "hidden"; chosen.name = job.button.name; chosen.value = job.button.value;
        form.appendChild(chosen);
      }
      job.button.disabled = true;
      job.button.setAttribute("aria-busy", "true");
      HTMLFormElement.prototype.submit.call(form);
    });
  }

  function init() {
    initFilter();
    initBulk();
    initAddRows();
    initConfirm();
  }
  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", init); } else { init(); }
}());
