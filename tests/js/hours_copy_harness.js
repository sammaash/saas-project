// Behavioural check of platform_admin/static/hours.js (no browser): node harness <script>.
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");

const inputs = [];
function day(n, pairs) {
  const more = { open: false };
  pairs.forEach(([start, end], i) => {
    for (const [edge, value] of [["start", start], ["end", end]]) {
      inputs.push({ name: `${edge}_${n}`, value, more: i ? more : null, closest: () => (i ? more : null) });
    }
  });
  return more;
}
day(1, [["09:00", "13:00"], ["14:00", "17:00"]]);
const tuesday = day(2, [["", ""], ["", ""]]);
day(3, [["10:00", "12:00"], ["", ""], ["15:00", "16:00"]]);
const saturday = day(6, [["08:00", "12:00"], ["", ""]]);
const values = (name) => inputs.filter((i) => i.name === name).map((i) => i.value);

let click = null;
const row = { hidden: true, querySelector: () => ({ addEventListener: (_, f) => { click = f; } }) };
const grid = { querySelectorAll: (sel) => inputs.filter((i) => i.name === /name='([^']+)'/.exec(sel)[1]) };
const document = { querySelector: (sel) => (sel === "[data-hours]" ? grid : row) };
vm.runInNewContext(src, { document });

assert.strictEqual(row.hidden, false);
click();
assert.deepStrictEqual(values("start_2"), ["09:00", "14:00"]);
assert.deepStrictEqual(values("end_2"), ["13:00", "17:00"]);
assert(tuesday.open);                                                  // a filled second shift is never folded away
assert.deepStrictEqual(values("start_3"), ["09:00", "14:00", ""]);     // a row Monday does not have is cleared
assert.deepStrictEqual(values("start_6"), ["08:00", ""]);              // the weekend is left alone
assert(!saturday.open);
vm.runInNewContext(src, { document: { querySelector: () => null } });  // other pages: does nothing
console.log("ok");
