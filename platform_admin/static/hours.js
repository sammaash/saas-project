/* Weekly hours of a specialist: "Copy Monday to Tuesday-Friday". The page works without it (the button
 * stays hidden). Nothing is saved until the owner presses Save weekly hours. CSP script-src 'self'. */
(function () {
  "use strict";
  var grid = document.querySelector("[data-hours]");
  var row = document.querySelector("[data-copy-hours-row]");
  if (!grid || !row) { return; }
  row.hidden = false;
  row.querySelector("[data-copy-hours]").addEventListener("click", function () {
    ["start", "end"].forEach(function (edge) {
      var monday = grid.querySelectorAll("input[name='" + edge + "_1']");
      for (var day = 2; day <= 5; day += 1) {
        var inputs = grid.querySelectorAll("input[name='" + edge + "_" + day + "']");
        for (var i = 0; i < inputs.length; i += 1) {
          inputs[i].value = monday[i] ? monday[i].value : "";
          var more = inputs[i].closest("details");
          if (more && inputs[i].value) { more.open = true; }
        }
      }
    });
  });
})();
