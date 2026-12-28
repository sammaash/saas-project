// Behavioural check of platform_admin/static/attention.js (T1104), no browser: node harness <script>.
// A fake page, fake timers and a fake fetch drive the real script. It only sets the tab title.
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");

function boot(responses) {
  const timers = [], fetched = [], touched = [], queue = responses.slice();
  const host = { getAttribute: (k) => (k === "data-url" ? "/t/T/attention/live" : null), appendChild: () => touched.push("append") };
  const doc = {
    title: "Chats \u00b7 Samma", hidden: false,
    getElementById: (id) => (id === "attn-live" ? host : null),
    createElement: (tag) => { touched.push(tag); return {}; },
    addEventListener() {},
  };
  const win = {
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimeout() {},
    AudioContext: function () { touched.push("sound"); },
  };
  const fetch = (url, opts) => {
    fetched.push({ url, headers: opts.headers });
    const r = queue.shift() || { status: 304 };
    return Promise.resolve({
      status: r.status, ok: r.status >= 200 && r.status < 300, redirected: !!r.redirected,
      headers: { get: (h) => ({ "content-type": r.type || "application/json", etag: r.etag || "" })[h.toLowerCase()] || "" },
      json: () => Promise.resolve(r.body),
    });
  };
  vm.runInNewContext(src, { document: doc, window: win, fetch, Date, parseInt, String });
  return { doc, win, timers, fetched, touched };
}
const tick = async () => { for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r)); };
const next = async (p) => { p.timers.filter((t) => t.ms === 30000).slice(-1)[0].fn(); await tick(); };
const ok = (count, etag) => ({ status: 200, etag, body: { count, items: [{ key: "k" + count, name: "Amina" }] } });

(async () => {
  // 1. The count is in the title, follows every answer, and goes at zero. Nothing is drawn or played.
  let p = boot([ok(2, '"a"'), ok(3, '"b"'), ok(120, '"c"'), ok(0, '"d"')]);
  await tick();
  assert.strictEqual(p.doc.title, "(2) Chats \u00b7 Samma");
  assert.strictEqual(p.fetched[0].url, "/t/T/attention/live");
  await next(p);
  assert.strictEqual(p.doc.title, "(3) Chats \u00b7 Samma");
  await next(p);
  assert.strictEqual(p.doc.title, "(99+) Chats \u00b7 Samma");
  await next(p);
  assert.strictEqual(p.doc.title, "Chats \u00b7 Samma");
  assert.deepStrictEqual(p.touched, []);

  // 2. Conditional requests: the ETag is sent back; 304 changes nothing.
  p = boot([ok(1, '"tag1"'), { status: 304 }]);
  await tick(); await next(p);
  assert.strictEqual(p.fetched[1].headers["If-None-Match"], '"tag1"');
  assert.strictEqual(p.fetched[1].headers.Accept, "application/json");
  assert.strictEqual(p.doc.title, "(1) Chats \u00b7 Samma");

  // 3. The session ending (401 / 403 / a redirect / not JSON) stops the check for good; a 5xx does not.
  for (const end of [{ status: 401 }, { status: 403 }, { status: 200, redirected: true, type: "text/html" }, { status: 200, type: "text/html" }]) {
    p = boot([end, ok(1, '"x"')]);
    await tick(); await next(p);
    assert.strictEqual(p.fetched.length, 1, JSON.stringify(end));
  }
  p = boot([{ status: 503 }, ok(1, '"x"')]);
  await tick(); await next(p);
  assert.strictEqual(p.doc.title, "(1) Chats \u00b7 Samma");

  // 4. A requested check is throttled; a page without the element does nothing.
  p = boot([ok(0, '"e"')]);
  await tick();
  p.win.SammaAttention.ping(); p.win.SammaAttention.ping(); await tick();
  assert.strictEqual(p.fetched.length, 1);
  vm.runInNewContext(src, { document: { getElementById: () => null, addEventListener() {} }, window: {} });
  console.log("ok");
})().catch((e) => { console.error(e); process.exit(1); });
