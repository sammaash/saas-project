// "Run a promotion" (T1061): suggestions, live WhatsApp preview, product limit, schedule toggle.
(function () {
  var form = document.querySelector("[data-promo-form]");
  if (!form) return;
  var max = parseInt(form.getAttribute("data-max-products"), 10) || 10;
  var message = form.querySelector("[data-promo-message]");
  var count = form.querySelector("[data-promo-count]");
  var bubble = form.querySelector("[data-promo-preview-body]");
  var list = form.querySelector("[data-promo-preview-products]");
  var limit = form.querySelector("[data-promo-limit]");
  var none = form.querySelector("[data-promo-none]");
  var boxes = Array.prototype.slice.call(form.querySelectorAll("[data-promo-products] input[type=checkbox]"));
  var schedule = form.querySelector("[data-promo-schedule]");

  function chosen() { return boxes.filter(function (b) { return b.checked; }); }
  function render() {
    count.textContent = message.value.length;
    bubble.textContent = message.value;
    list.textContent = "";
    chosen().forEach(function (b) {
      var li = document.createElement("li");
      li.textContent = (b.getAttribute("data-name") || "").slice(0, 50);
      list.appendChild(li);
    });
    if (none) none.checked = chosen().length === 0;
  }
  boxes.forEach(function (b) {
    b.addEventListener("change", function () {
      if (chosen().length > max) { b.checked = false; if (limit) limit.hidden = false; }
      else if (limit) limit.hidden = true;
      render();
    });
  });
  if (none) none.addEventListener("change", function () {
    if (none.checked) boxes.forEach(function (b) { b.checked = false; });
    render();
  });
  Array.prototype.forEach.call(form.querySelectorAll("[data-promo-suggestion]"), function (button) {
    button.addEventListener("click", function () {
      message.value = button.getAttribute("data-promo-suggestion");
      render();
      message.focus();
    });
  });
  Array.prototype.forEach.call(form.querySelectorAll("[data-promo-when]"), function (radio) {
    radio.addEventListener("change", function () {
      schedule.hidden = form.querySelector("[data-promo-when]:checked").value !== "later";
    });
  });
  message.addEventListener("input", render);
  render();
})();
