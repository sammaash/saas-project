// Behavioural check of platform_admin/static/embedded_signup.js (no browser): node harness <script>.
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");

function run(purpose, event, codeOnly) {
  return new Promise((resolve) => {
    const attrs = { "data-start-url": "/s", "data-complete-url": "/c", "data-csrf": "t", "data-channel": "ch",
                    "data-purpose": purpose, "data-return-url": purpose ? "/back" : "" };
    const root = { getAttribute: (k) => (k in attrs && attrs[k] !== "" ? attrs[k] : null) };
    const status = { textContent: "" };
    let click = null, onMessage = null, loginCb = null;
    const button = { addEventListener: (_, f) => { click = f; }, disabled: false };
    const nav = { assigned: null, reloaded: false };
    const els = { "es-connect": root, "es-connect-button": button, "es-connect-status": status };
    const window = {
      FB: { init() {}, login(cb) { loginCb = cb; } },
      location: { assign: (u) => { nav.assigned = u; }, reload: () => { nav.reloaded = true; } },
      addEventListener: (_, f) => { onMessage = f; },
    };
    const posted = [];
    const fetch = (url, opts) => { if (url === "/c") posted.push(JSON.parse(opts.body)); return Promise.resolve({
      status: 200,
      json: () => Promise.resolve(url === "/s"
        ? { ok: true, state: "st", app_id: "1", config_id: "2", graph_version: "v1", es_version: "v5" }
        : { ok: true }),
    }); };
    const document = { getElementById: (i) => els[i] || null, querySelector: () => null,
                       querySelectorAll: () => [], createElement: () => ({}), head: { appendChild() {} } };
    vm.runInNewContext(src, { window, document, fetch, URL, JSON, Array, console });
    click();
    setTimeout(() => {
      if (!codeOnly) {
        onMessage({ origin: "https://www.facebook.com",
                    data: JSON.stringify({ type: "WA_EMBEDDED_SIGNUP", event, data: {} }) });
      }
      if (codeOnly || event.startsWith("FINISH")) { loginCb({ authResponse: { code: "fake" } }); }
      setTimeout(() => resolve({ ...nav, posted }), 20);
    }, 20);
  });
}

(async () => {
  const bad = [];
  let n = await run("catalogue_access", "FINISH");
  if (n.assigned !== "/back" || n.reloaded) bad.push("finish+purpose should go to return url");
  n = await run("catalogue_access", "CANCEL");
  if (n.assigned || !n.reloaded) bad.push("cancel should reload, not redirect");
  // T1084: a General login sends no WA_EMBEDDED_SIGNUP message: the code alone is reported.
  n = await run("catalogue_access", null, true);
  if (n.assigned !== "/back" || n.reloaded) bad.push("code-only catalogue login should go to return url");
  const body = n.posted[0] || {};
  if (n.posted.length !== 1 || body.event !== "FINISH" || body.code !== "fake" || body.purpose !== "catalogue_access"
      || "waba_id" in body || "phone_number_id" in body) bad.push("code-only catalogue login should post event FINISH + code + purpose only");
  n = await run("catalogue_access", "FINISH");
  if (n.posted.length !== 1) bad.push("a FINISH message plus the code must be reported once");
  n = await run("", "FINISH");
  if (n.assigned || !n.reloaded) bad.push("plain connect should reload");
  if (bad.length) { console.error(bad.join("; ")); process.exit(1); }
  console.log("ok");
})();
