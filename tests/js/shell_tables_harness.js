// Behavioural check of the phone tables in platform_admin/static/shell.js (no browser): node harness <script>.
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");

function classes(...names) {
  const set = new Set(names);
  return { add: (n) => set.add(n), remove: (n) => set.delete(n), contains: (n) => set.has(n), toggle() {} };
}
function cell(text, { control = "", colSpan = 1, tag = "TD", label } = {}) {
  const attrs = label === undefined ? {} : { "data-label": label };
  return { textContent: text, colSpan, tagName: tag, classList: classes(),
           hasAttribute: (k) => k in attrs, getAttribute: (k) => (k in attrs ? attrs[k] : null),
           setAttribute: (k, v) => { attrs[k] = v; },
           querySelector: (sel) => (control && sel.split(", ").includes(control) ? {} : null) };
}
function table(heads, rows) {
  const headRow = { cells: heads.map((h) => cell(h, { tag: "TH" })) };
  const body = { rows: rows.map((cells) => ({ cells })) };
  return { tHead: { rows: [headRow] }, tBodies: [body], rows: [headRow, ...body.rows],
           parentElement: { classList: classes("table-wrap") }, classList: classes(), closest: () => null };
}
function run(...tables) {
  const document = {
    documentElement: { classList: classes() }, readyState: "complete", activeElement: null,
    body: { classList: classes(), getAttribute: () => null },
    getElementById: () => null, querySelector: () => null, addEventListener() {}, createElement: () => ({}),
    querySelectorAll: (sel) => (sel === "main table" ? tables : []),
  };
  const window = { matchMedia: () => ({ matches: false, addEventListener() {} }), addEventListener() {}, setTimeout() {},
                   localStorage: { getItem: () => null, setItem() {}, removeItem() {} } };
  vm.runInNewContext(src, { window, document, navigator: {}, Array, console });
}

const name = cell("Amina"), email = cell("\u2014"), total = cell(" 5 "), dashLink = cell("\u2014", { control: "a" });
const box = cell("Pick", { control: "input" }), second = cell("\u2013");
const choice = cell("\u2014", { control: "select" }), action = cell("Remove", { control: "button" });
const full = cell("No customers yet.", { colSpan: 4 }), emptyTitle = cell("\u2014");
const t = table(["Name", "Email", "Total", ""], [[name, email, total, dashLink], [box, second], [action, choice], [full], [emptyTitle]]);
run(t);
assert(t.classList.contains("cards"));
assert.deepStrictEqual([name, email, total, dashLink].map((c) => c.getAttribute("data-label")), ["Name", "Email", "Total", ""]);
assert(name.classList.contains("row-title"));                 // the first cell names the row
assert(!email.classList.contains("row-title") && email.classList.contains("no-value"));
assert(!total.classList.contains("no-value"));
assert(!dashLink.classList.contains("no-value"));             // a dash that is a link stays reachable
assert(!box.classList.contains("row-title"));                 // a checkbox is a control, not a title
assert(!action.classList.contains("row-title") && !choice.classList.contains("no-value"));
assert(second.classList.contains("no-value"));
assert(full.classList.contains("full-row") && !full.classList.contains("row-title"));  // "No customers yet."
assert(emptyTitle.classList.contains("row-title") && !emptyTitle.classList.contains("no-value")); // a row keeps its title
console.log("ok");
