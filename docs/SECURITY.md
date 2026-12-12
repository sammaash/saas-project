# Security notes

## CSRF tokens are masked per response (T1029)

Every state-changing request needs a CSRF token (`platform_admin/csrf.py`). The session keeps
one random secret (32 bytes, `secrets.token_urlsafe`). The secret is **never** written to a
response body.

**Why.** Railway's edge proxy gzips dynamic HTML itself, even though the app compresses only
`/static`, and the app cannot turn that off. A token that is the same string on every page,
next to text an attacker can influence (search boxes, names, message previews), can be
recovered from changes in compressed length (the BREACH class of attack).

**How.** Each render of `csrf_token()` (used by `csrf_field()`, the bookings `csrf()` macro,
and `data-csrf` attributes) outputs `base64url(pad || pad XOR secret)` with a fresh random pad.
Two renders of the same page therefore differ, and both validate. `protect()` accepts the
masked value from the `csrf_token` form field or the `X-CSRF-Token` header, unmasks it and
compares with `hmac.compare_digest`. Malformed, wrong-length or tampered values get the same
400 as before. JavaScript keeps sending whatever the page gave it. `rotate()`, the
`/webhooks/whatsapp` exemption and `SAFE_METHODS` are unchanged.

**Transition window.** For one release the raw secret is also accepted, so forms that were open
during the deploy still submit. That path logs at INFO (no token value) and is marked
`TODO(2026-12-26)` in `csrf.protect`. Remove the branch and
`test_raw_secret_is_accepted_during_transition` after that date.

**Rule for new code.** Always render tokens with `csrf_token()` / `csrf_field()`. Never put
`session["csrf_token"]` into a page or JSON (a test enforces this).
