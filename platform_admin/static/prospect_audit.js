// Prospect audit report: the Print / Save as PDF button (inline scripts are blocked by the CSP).
document.querySelectorAll("[data-print]").forEach(function (button) {
  button.addEventListener("click", function () { window.print(); });
});
