// Bot Studio areas (UX redesign 2026-12).
//
// Every area is already in the page; the server hides all but the one named by ?s=. This
// progressive enhancement switches areas without a reload and keeps the URL in step, so the
// back button and a shared link open the same area. Without JavaScript the links still work.
(function () {
  "use strict";

  var areas = Array.prototype.slice.call(document.querySelectorAll("[data-area]"));
  if (areas.length === 0) {
    return;
  }
  var navLinks = Array.prototype.slice.call(document.querySelectorAll(".subnav [data-area-link]"));

  function show(name, push) {
    var found = areas.some(function (area) { return area.getAttribute("data-area") === name; });
    if (!found) {
      return false;
    }
    areas.forEach(function (area) {
      area.hidden = area.getAttribute("data-area") !== name;
    });
    navLinks.forEach(function (link) {
      var on = link.getAttribute("data-area-link") === name;
      link.classList.toggle("active", on);
      if (on) {
        link.setAttribute("aria-current", "page");
      } else {
        link.removeAttribute("aria-current");
      }
    });
    if (push) {
      var url = new URL(window.location.href);
      url.searchParams.set("s", name);
      url.hash = "";
      window.history.pushState({ area: name }, "", url.toString());
      window.scrollTo(0, 0);
    }
    return true;
  }

  document.addEventListener("click", function (event) {
    var link = event.target.closest ? event.target.closest("[data-area-link]") : null;
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) {
      return;
    }
    if (show(link.getAttribute("data-area-link"), true)) {
      event.preventDefault();
    }
  });

  window.addEventListener("popstate", function () {
    show(new URL(window.location.href).searchParams.get("s") || "home", false);
  });

  // A link to a section anchor (for example #config-menu) opens the area that contains it.
  if (window.location.hash) {
    var target = document.getElementById(window.location.hash.slice(1));
    var area = target && target.closest("[data-area]");
    if (area && area.hidden) {
      show(area.getAttribute("data-area"), false);
      target.scrollIntoView();
    }
  }
})();
