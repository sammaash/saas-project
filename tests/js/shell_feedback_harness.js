// Behavioural check of the instant tap feedback in platform_admin/static/shell.js: node harness <script>.
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");
const ORIGIN = "https://samma.example.test";

const classes = () => { const s = new Set(); return { add: (n) => s.add(n), remove: (n) => s.delete(n), contains: (n) => s.has(n), toggle() {} }; };
const root = { classList: classes() }, on = { doc: {}, win: {} }, links = [];
let timers = [], ids = 0;
const add = (where) => (name, fn) => { (where[name] = where[name] || []).push(fn); };
function HTMLFormElement() {}
const document = {
  documentElement: root, readyState: "complete", activeElement: null,
  body: { classList: classes(), getAttribute: () => null },
  getElementById: () => null, querySelector: () => null, addEventListener: add(on.doc),
  querySelectorAll: (sel) => (sel === ".is-next" ? links.filter((l) => l.classList.contains("is-next")) : []),
};
const window = {
  matchMedia: () => ({ matches: false, addEventListener() {} }), addEventListener: add(on.win),
  setTimeout: (fn, ms) => { ids += 1; timers.push({ fn, ms, id: ids }); return ids; }, clearTimeout: (id) => { timers = timers.filter((t) => t.id !== id); },
  location: { origin: ORIGIN, href: ORIGIN + "/t/T/inbox" }, localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
};
vm.runInNewContext(src, { window, document, navigator: {}, Array, console, HTMLFormElement });

function link(path, { target = "", download = false } = {}) {
  const url = new URL(path, ORIGIN + "/t/T/inbox");
  const el = { href: url.href, origin: url.origin, hash: url.hash, target, classList: classes(), hasAttribute: (n) => n === "download" && download };
  el.closest = (sel) => (sel === "a[href]" ? el : null);
  links.push(el);
  return el;
}
const flush = (ms) => { const due = timers.filter((t) => t.ms === ms); timers = timers.filter((t) => t.ms !== ms); due.forEach((t) => t.fn()); };
const click = (el, over = {}) => { on.doc.click.forEach((fn) => fn(Object.assign({ target: el, button: 0, defaultPrevented: false }, over))); flush(0); };
const leaving = () => root.classList.contains("is-leaving");
const show = () => on.win.pageshow.forEach((fn) => fn({}));

const a = link("/t/T/catalogue"), b = link("/t/T/settings");
click(a);
assert.ok(leaving() && a.classList.contains("is-next"));
click(b);                                                        // a second tap moves the light
assert.ok(!a.classList.contains("is-next") && b.classList.contains("is-next"));
show();                                                          // coming back clears it
assert.ok(!leaving() && !b.classList.contains("is-next"));

for (const [el, over] of [[link("/t/T/quotations/1/pdf"), {}], [link("/t/T/quotations/1/pdf?download=1"), {}], [link("/x", { target: "_blank" }), {}],
  [link("/x", { download: true }), {}], [link("#composer-input"), {}], [link("https://other.example.test/"), {}],
  [a, { ctrlKey: true }], [a, { button: 1 }], [a, { defaultPrevented: true }]]) {
  click(el, over);
  assert.ok(!leaving(), el.href + JSON.stringify(over));
}

click(a);                                                        // a page that never comes: the bar goes away
flush(15000);
assert.ok(!leaving() && !a.classList.contains("is-next"));

const form = Object.assign(new HTMLFormElement(), { action: ORIGIN + "/t/T/inbox/1/mode", target: "", hasAttribute: () => false });
const button = { form, setAttribute() {}, removeAttribute() {} };
on.doc.submit.forEach((fn) => fn({ target: form, submitter: button, defaultPrevented: false }));
flush(0);
assert.ok(leaving() && button.disabled);
console.log("ok");
