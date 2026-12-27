// Behavioural check of platform_admin/static/attention.js (T1104), no browser: node harness <script>.
// A fake page, fake timers, a fake fetch and a fake localStorage drive the real script.
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");

function makeEl(tag) {
  const el = {
    tag, children: [], className: "", attrs: {}, listeners: {}, _text: "", parentNode: null,
    set textContent(v) { this._text = String(v); this.children = []; },
    get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    insertBefore(c, ref) { c.parentNode = this; const i = this.children.indexOf(ref); this.children.splice(i < 0 ? this.children.length : i, 0, c); return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); c.parentNode = null; },
    get firstChild() { return this.children[0] || null; },
    addEventListener(name, fn) { (this.listeners[name] = this.listeners[name] || []).push(fn); },
    click() { (this.listeners.click || []).forEach((f) => f({})); },
    querySelector(sel) { return find(this, sel); },
  };
  return el;
}
function find(root, sel) {
  const want = sel[0] === "." ? (e) => e.className.split(" ").includes(sel.slice(1))
    : sel[0] === "[" ? (e) => sel.slice(1, -1) in e.attrs : () => false;
  for (const c of root.children || []) { if (want(c)) return c; const d = find(c, sel); if (d) return d; }
  return null;
}
function all(root, cls, out = []) { for (const c of root.children) { if (c.className.split(" ").includes(cls)) out.push(c); all(c, cls, out); } return out; }

function boot({ stored = {}, openChat = "", hidden = false, responses, active = true } = {}) {
  const host = makeEl("div");
  host.attrs = { "data-url": "/t/T/attention/live", "data-tenant": "T", "data-needs-url": "/t/T/inbox?view=needs_you" };
  const zone = makeEl("div"); zone.className = "attn-toasts"; host.appendChild(zone);
  const mute = makeEl("button"); mute.attrs["data-attn-mute"] = ""; host.appendChild(mute);
  const chats = makeEl("div"); chats.attrs["data-open-chat"] = openChat;
  const store = Object.assign({}, stored);
  const timers = []; const fetched = []; const beeps = [];
  const queue = responses.slice();
  const doc = {
    title: "Chats \u00b7 Samma", hidden,
    getElementById: (id) => (id === "attn-live" ? host : id === "chats" ? (openChat !== null ? chats : null) : null),
    createElement: makeEl, listeners: {},
    addEventListener(name, fn) { (this.listeners[name] = this.listeners[name] || []).push(fn); },
  };
  const win = {
    localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } },
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimeout: () => {},
    navigator: { userActivation: { hasBeenActive: active } },
    AudioContext: function () {
      this.state = "running"; this.currentTime = 0; this.destination = {};
      this.createOscillator = () => { beeps.push(1); return { frequency: {}, connect() {}, start() {}, stop() {} }; };
      this.createGain = () => ({ gain: { setValueAtTime() {}, exponentialRampToValueAtTime() {} }, connect() {} });
    },
  };
  const ctx = {
    document: doc, window: win, setTimeout: win.setTimeout, clearTimeout: win.clearTimeout, Date,
    encodeURIComponent, JSON, Array, Object, parseInt, String,
    fetch: (url, opts) => {
      fetched.push({ url, headers: opts.headers });
      const r = queue.shift() || { status: 304 };
      return Promise.resolve({
        status: r.status, ok: r.status >= 200 && r.status < 300, redirected: !!r.redirected,
        headers: { get: (h) => ({ "content-type": r.type || "application/json", etag: r.etag || "" })[h.toLowerCase()] || "" },
        json: () => Promise.resolve(r.body),
      });
    },
  };
  win.window = win;
  vm.runInNewContext(src, Object.assign(ctx, { window: win }));
  return { zone, mute, doc, win, store, timers, fetched, beeps, host };
}
const periodic = (p) => p.timers.filter((t) => t.ms === 30000).slice(-1)[0];
const tick = () => new Promise((r) => setImmediate(r));
const item = (key, over = {}) => Object.assign({ key, kind: "order", label: "New order", text: "New order ORD-1", name: "Amina", conversation_id: "c-" + key, url: "/t/T/inbox/c-" + key }, over);
const ok = (items, count, etag) => ({ status: 200, etag: '"' + (etag || "e" + Math.random()) + '"', body: { count: count === undefined ? items.length : count, items } });

(async () => {
  // 1. The first answer after the page opened announces nothing (items that existed before), sets the title.
  let p = boot({ responses: [ok([item("a"), item("b")], 2, "e1")] });
  await tick(); await tick();
  assert.strictEqual(p.zone.children.length, 0);
  assert.strictEqual(p.doc.title, "(2) Chats \u00b7 Samma");
  assert.deepStrictEqual(JSON.parse(p.store["samma.attn.seen.T"]), ["a", "b"]);
  assert.strictEqual(p.beeps.length, 0);
  assert.strictEqual(p.fetched[0].url, "/t/T/attention/live");          // no chat open: no ?c=
  assert.strictEqual(p.timers[0].ms, 30000);                             // the periodic check: every 30 s

  // 2. A new key is announced once, with name and reason as TEXT; the same key never again, nor after a reload.
  const evil = item("c", { name: "<img src=x onerror=alert(1)>", text: "Looking for: <b>x</b>" });
  p = boot({ stored: { "samma.attn.seen.T": JSON.stringify(["a"]) }, responses: [ok([item("a")], 1, "e1"), ok([item("a"), evil], 2, "e2"), ok([item("a"), evil], 2, "e3")] });
  await tick(); await tick();
  periodic(p).fn(); await tick(); await tick();                          // second check (30 s later)
  assert.strictEqual(p.zone.children.length, 1);
  const toast = p.zone.children[0];
  assert.strictEqual(find(toast, ".attn-toast-name").children.length, 0);  // text, not markup
  assert.strictEqual(find(toast, ".attn-toast-name").textContent, "<img src=x onerror=alert(1)>");
  assert.strictEqual(find(toast, ".attn-toast-text").textContent, "Looking for: <b>x</b>");
  assert.strictEqual(find(toast, ".attn-toast-link").getAttribute("href"), "/t/T/inbox/c-c");
  assert.strictEqual(p.beeps.length, 1);
  p.timers.filter((t) => t.ms === 30000).slice(-1)[0].fn(); await tick(); await tick();   // same key again: nothing new
  assert.strictEqual(p.zone.children.length, 1);
  assert.strictEqual(p.beeps.length, 1);
  const again = boot({ stored: p.store, responses: [ok([item("a"), evil], 2, "e9")] });   // a reload / second tab
  await tick(); await tick();
  assert.strictEqual(again.zone.children.length, 0);

  // 3. Conditional requests: the ETag is sent back; 304 changes nothing.
  p = boot({ responses: [ok([], 0, "tag1"), { status: 304 }] });
  await tick(); await tick();
  periodic(p).fn(); await tick();
  assert.strictEqual(p.fetched[1].headers["If-None-Match"], '"tag1"');
  assert.strictEqual(p.fetched[1].headers.Accept, "application/json");

  // 4. The chat that is open and visible is not announced; a hidden tab is.
  for (const hidden of [false, true]) {
    p = boot({ openChat: "c-z", hidden, responses: [ok([], 0, "e1"), ok([item("z")], 1, "e2")] });
    await tick(); await tick();
    periodic(p).fn(); await tick(); await tick();
    assert.strictEqual(p.zone.children.length, hidden ? 1 : 0, "hidden=" + hidden);
    assert.ok(p.fetched[1].url.endsWith("?c=c-z"));
  }

  // 5. At most 3 pop-ups, the rest as "and N more"; dismissing one brings the next.
  const five = [1, 2, 3, 4, 5].map((n) => item("k" + n));
  p = boot({ responses: [ok([], 0, "e1"), ok(five, 5, "e2")] });
  await tick(); await tick();
  periodic(p).fn(); await tick(); await tick();
  assert.strictEqual(all(p.zone, "attn-toast").length, 3);
  const more = find(p.zone, ".attn-more");
  assert.strictEqual(more.firstChild.textContent, "and 2 more");
  assert.strictEqual(more.firstChild.getAttribute("href"), "/t/T/inbox?view=needs_you");
  assert.strictEqual(p.beeps.length, 1);                                  // one sound for the batch
  find(all(p.zone, "attn-toast")[0], ".attn-toast-close").click();
  assert.strictEqual(all(p.zone, "attn-toast").length, 3);
  assert.strictEqual(find(p.zone, ".attn-more").firstChild.textContent, "and 1 more");
  assert.strictEqual(p.zone.getAttribute("role"), null);                  // role=status is on the page container

  // 6. Mute: remembered per device, no sound while muted; no sound before the first click, and never an error.
  p = boot({ stored: { "samma.attn.muted": "true" }, responses: [ok([], 0, "e1"), ok([item("m")], 1, "e2")] });
  assert.strictEqual(p.mute.getAttribute("aria-pressed"), "true");
  await tick(); await tick(); periodic(p).fn(); await tick(); await tick();
  assert.strictEqual(p.zone.children.length, 1);
  assert.strictEqual(p.beeps.length, 0);
  p.mute.click();                                                         // unmute: stored, plays a sample
  assert.strictEqual(p.store["samma.attn.muted"], "false");
  assert.strictEqual(p.mute.textContent, "Sound on");
  assert.strictEqual(p.beeps.length, 1);
  p = boot({ active: false, responses: [ok([], 0, "e1"), ok([item("q")], 1, "e2")] });   // before any click
  await tick(); await tick(); periodic(p).fn(); await tick(); await tick();
  assert.strictEqual(p.zone.children.length, 1);                          // the pop-up still shows
  assert.strictEqual(p.beeps.length, 0);                                  // the sound is silently skipped

  // 7. A sound that throws is swallowed.
  p = boot({ responses: [ok([], 0, "e1"), ok([item("t")], 1, "e2")] });
  p.win.AudioContext = function () { throw new Error("blocked"); };
  await tick(); await tick(); periodic(p).fn(); await tick(); await tick();
  assert.strictEqual(p.zone.children.length, 1);

  // 8. The session ending (401 / 403 / a redirect / not JSON) stops the check for good.
  for (const end of [{ status: 401 }, { status: 403 }, { status: 200, redirected: true, type: "text/html" }, { status: 200, type: "text/html" }]) {
    p = boot({ responses: [end, ok([item("x")], 1, "e1")] });
    await tick(); await tick();
    const before = p.fetched.length;
    p.timers.filter((t) => t.ms === 30000).forEach((t) => t.fn()); await tick(); await tick();
    assert.strictEqual(p.fetched.length, before, JSON.stringify(end));
    assert.strictEqual(p.zone.children.length, 0);
  }

  // 9. A requested check is throttled; the page works without the container (other pages) too.
  p = boot({ responses: [ok([], 0, "e1"), ok([], 0, "e2")] });
  await tick(); await tick();
  p.win.SammaAttention.ping(); p.win.SammaAttention.ping(); await tick();
  assert.strictEqual(p.fetched.length, 1);                                // less than 5 s since the last check
  // decide(): the pure rule
  const d = p.win.SammaAttention.decide;
  assert.strictEqual(JSON.stringify(d(["a"], [item("a"), item("b")], { first: false, openChat: "", visible: true }).notify.map((i) => i.key)), '["b"]');
  assert.strictEqual(d([], [item("a")], { first: true, openChat: "", visible: true }).notify.length, 0);
  assert.strictEqual(d([], [{ nokey: 1 }, { key: 7 }], { first: false, openChat: "", visible: true }).notify.length, 0);
  const big = []; for (let n = 0; n < 400; n++) big.push(item("n" + n));
  assert.strictEqual(d([], big, { first: true, openChat: "", visible: true }).seen.length, 300);   // the memory is capped
  const idle = { getElementById: () => null, addEventListener() {} };
  vm.runInNewContext(src, { document: idle, window: {} });                // no container: does nothing
  console.log("ok");
})().catch((e) => { console.error(e); process.exit(1); });
