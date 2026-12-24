// WhatsApp Embedded Signup (v5) launcher for the tenant portal.
// Meta's official flow: FB.login with a Facebook Login for Business configuration, plus the
// WA_EMBEDDED_SIGNUP session-info message. No token ever reaches this page: the code is
// exchanged on the server.
(function () {
  "use strict";
  var root = document.getElementById("es-connect");
  if (!root) { return; }
  var button = document.getElementById("es-connect-button");
  var status = document.getElementById("es-connect-status");
  var startUrl = root.getAttribute("data-start-url");
  var completeUrl = root.getAttribute("data-complete-url");
  var csrf = root.getAttribute("data-csrf");
  // "catalogue_access" is the separate catalogue sign-up (WhatsApp catalogue page); empty means the
  // normal Connect WhatsApp flow. After it finishes the browser goes to data-return-url.
  var purpose = root.getAttribute("data-purpose") || "";
  var returnUrl = root.getAttribute("data-return-url") || "";
  var session = null;      // {state, app_id, config_id, graph_version, es_version}
  var info = null;         // session-info event from Meta
  var code = null;         // exchangeable code from FB.login
  var reported = false;

  function say(text) { status.textContent = text; }

  // Accept messages only from Meta's own hosts: exactly facebook.com or a subdomain.
  function fromMeta(origin) {
    try {
      var host = new URL(origin).hostname;
      return host === "facebook.com" || host.slice(-13) === ".facebook.com";
    } catch (e) { return false; }
  }

  function post(url, body) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify(body || {})
    }).then(function (r) { return r.json().then(function (j) { j.httpStatus = r.status; return j; }); });
  }

  // "Give catalogue access" uses a General Facebook Login for Business configuration. Meta sends no
  // WA_EMBEDDED_SIGNUP message for it, so the code alone is reported (event FINISH). The server uses
  // neither the event nor any id for this purpose.
  function reportCatalogue() {
    if (reported || !session || !code) { return; }
    reported = true;
    say("Finishing with Meta...");
    post(completeUrl, { state: session.state, event: "FINISH", code: code, purpose: purpose })
      .then(function () { if (returnUrl) { window.location.assign(returnUrl); } else { window.location.reload(); } },
            function () { say("Could not reach Samma. Reload the page to see the status."); });
  }

  function report() {
    if (purpose === "catalogue_access" && !info) { reportCatalogue(); return; }
    // Report once, when we know how the flow ended (and have the code on success).
    if (reported || !session || !info) { return; }
    var finished = info.event === "FINISH" || info.event === "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING";
    if (finished && !code) { return; }
    reported = true;
    var data = info.data || {};
    var body = { state: session.state, event: info.event };
    if (finished) {
      body.code = code;
      // Meta's newer session info names the account in messaging_account_ids (the same id
      // the API calls the WhatsApp Business Account) instead of waba_id. Use it only when
      // exactly one account was shared, so the choice is never ambiguous.
      var accounts = Array.isArray(data.messaging_account_ids) ? data.messaging_account_ids : [];
      body.waba_id = data.waba_id || (accounts.length === 1 ? accounts[0] : undefined);
      body.phone_number_id = data.phone_number_id;
      body.business_id = data.business_id;
    } else if (info.event === "CANCEL") {
      body.current_step = data.current_step;
    } else {
      body.error_code = data.error_code;
      body.error_message = data.error_message;
    }
    say(finished ? "Finishing setup with Meta..." : "Recording what happened...");
    post(completeUrl, body).then(function (result) {
      if (!result.ok) { say(result.error || "Setup failed."); }
      else if (finished && purpose && returnUrl) { window.location.assign(returnUrl); }
      else { window.location.reload(); }
    }, function () { say("Could not reach Samma. Reload the page to see the status."); });
  }

  window.addEventListener("message", function (event) {
    if (!fromMeta(event.origin)) { return; }
    var data;
    try { data = typeof event.data === "string" ? JSON.parse(event.data) : event.data; }
    catch (e) { return; }
    if (!data || data.type !== "WA_EMBEDDED_SIGNUP") { return; }
    if (["FINISH", "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING", "CANCEL", "ERROR"].indexOf(data.event) < 0) { return; }
    // Catalogue access completes on the code alone; only a cancel or an error message is reported.
    if (purpose === "catalogue_access" && data.event.indexOf("FINISH") === 0) { return; }
    info = data;
    report();
  });

  // Embedded Signup v5 offers the WhatsApp Business app flow by default. The server returns
  // `features` (the opt-out) for every launch except "Business app" with coexistence switched on,
  // so the extras are {version, features: [{name, enabled: false}]} there and only {version} when
  // coexistence is allowed. (featureType is a v4-only setting and is not sent.)
  function extras() {
    var result = { version: session.es_version };
    if (session.features && session.features.length) { result.features = session.features; }
    return result;
  }

  function chosenMode() {
    var picked = document.querySelector("input[name='es-mode']:checked");
    return picked ? picked.value : null;
  }

  function launch() {
    window.FB.init({ appId: session.app_id, autoLogAppEvents: false, xfbml: false,
                     version: session.graph_version });
    window.FB.login(function (response) {
      if (response && response.authResponse && response.authResponse.code) {
        code = response.authResponse.code;
        report();
      } else if (!info) {
        say("The Meta window was closed before setup finished.");
        button.disabled = false;
      }
    }, {
      config_id: session.config_id,
      response_type: "code",
      override_default_response_type: true,
      extras: extras()
    });
  }

  function loadSdk(callback) {
    if (window.FB) { callback(); return; }
    var script = document.createElement("script");
    script.src = "https://connect.facebook.net/en_US/sdk.js";
    script.async = true;
    script.defer = true;
    script.crossOrigin = "anonymous";
    script.onload = callback;
    script.onerror = function () { say("Meta's sign-in could not be loaded. Check your connection and try again."); };
    document.head.appendChild(script);
  }

  // The Business-app notes only apply to that option.
  var notes = document.getElementById("es-business-app-notes");
  function syncNotes() { if (notes) { notes.hidden = chosenMode() === "new_number"; } }
  Array.prototype.forEach.call(document.querySelectorAll("input[name='es-mode']"),
    function (radio) { radio.addEventListener("change", syncNotes); });
  syncNotes();

  button.addEventListener("click", function () {
    button.disabled = true;
    say("Starting...");
    var mode = chosenMode();
    var startBody = purpose ? { purpose: purpose, channel: root.getAttribute("data-channel") || undefined } : (mode ? { mode: mode } : {});
    post(startUrl, startBody).then(function (result) {
      if (!result.ok) { say(result.error || "Could not start."); button.disabled = false; return; }
      session = result; info = null; code = null; reported = false;
      loadSdk(launch);
      say("Follow the steps in Meta's window.");
    }, function () { say("Could not reach Samma."); button.disabled = false; });
  });
}());
