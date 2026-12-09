# Activating a WhatsApp channel (platform administrators)

After a client finishes Meta embedded signup their channel is saved as `pending`. A platform
administrator makes it live from **Businesses → (business) → WhatsApp → Activation readiness**.

## Policy: `PLATFORM_CHANNEL_ACTIVATION`

| Value | Meaning |
|---|---|
| `off` (default, also unset) | The *Activate channel* action is refused (HTTP 403). The readiness panel is still shown, with the button disabled. |
| `checked` | A channel can be activated only when every blocking readiness check passes. **Production only**: the app refuses to boot with `checked` when `SAAS_ENVIRONMENT=staging`, and `db/staging_preflight.py` fails on it. |

Any other value stops the app at boot. `PLATFORM_ALLOW_ACTIVE_CHANNELS` is unchanged and
independent (operator/CLI and the legacy status route); the new button never reads it.

**Production setting:** `PLATFORM_CHANNEL_ACTIVATION=checked`, leave
`PLATFORM_ALLOW_ACTIVE_CHANNELS=0`. No other change, no redeploy cycle per client.

## Readiness checks (server side, run fresh at click time; on page load only the non-Meta checks run)

Blocking:

1. The tenant is `active`.
2. The channel is `pending` or `disabled` and belongs to the tenant in the URL (otherwise 404).
3. A business number is recorded (needed for the confirmation).
4. An encrypted business token exists, is not revoked or expired and can be decrypted.
5. If the channel came from embedded signup, its newest signup session is `ready`.
6. Live, read-only Meta call with the channel's own token: the phone number status is `CONNECTED`.
7. Live, read-only Meta call: the WABA is subscribed to this platform's app (`META_APP_ID`).

A Meta read failure (timeout, error, unreadable reply) is "not ready", with the reason shown.

Warnings (never block, because replies to customers still work): Meta payment-method error
`141006`, display name not approved, number verification not complete.

## Confirmation and audit

The administrator types the last 4 digits of the business number (server-rendered form, no
JavaScript dialog). Activation then runs in **one database transaction**: the status change and
an audit record `channel.activated_checked` (admin, channel, tenant, masked number, every check
result, the warnings shown). If either fails, neither is kept. *Disable channel* is always
available and runs no checks.

## Page views do not read Meta

Opening the WhatsApp tab runs only the non-Meta checks (account, channel, number, token, signup).
The two Meta checks show "Not checked". The Activate button is enabled as soon as no blocking
check has failed, so activation is one click plus the last-4 confirmation: the click re-runs every
check live (including both Meta reads) and, if one fails, refuses with the reason (HTTP 409) and
shows the panel. **Check with Meta** (`POST /tenants/<id>/whatsapp/<channel_id>/check`, one
channel, read-only) is an optional preview of that live read. It is never authoritative.

What the Activate button means: "run every check live now and activate only if they all pass".
An enabled button is not a promise that Meta is ready; the Meta lines stay provisional ("Not
checked") until the click (or a preview) reads Meta, and the page says so next to the button.
