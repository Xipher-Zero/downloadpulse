# Authentication

DownloadPulse supports three authentication mechanisms while retaining intentional no-auth operation for trusted standalone/LAN deployments:

- **Username & Password** for browser sign-in, with the same credentials also available to REST clients through HTTP Basic authentication;
- **OpenID Connect (OIDC)** for browser sign-in through a standards-compliant identity provider;
- **Integration-account API tokens** for automation, Prometheus, scripts, and other machine clients.

Authentication is configured under **Settings → Authentication**. The normal application settings page no longer owns authentication controls.

## Deployment modes

The interactive authentication state is one of:

| Mode | Browser access | Machine access |
|---|---|---|
| No authentication | Open | API is open as well |
| Username & Password | DownloadPulse login page | HTTP Basic; Integration tokens |
| OIDC | OIDC login | Integration tokens |
| Username & Password + OIDC | OIDC is presented as the preferred path; local password remains available | HTTP Basic and/or Integration tokens |

Integration tokens are supplemental. They do **not** create a token-only deployment mode, and they do not turn an intentionally open installation into a protected one.

## External access and canonical origin

When DownloadPulse is exposed through an HTTPS reverse proxy, configure the exact externally reachable origin even if only Username & Password authentication is enabled. The same canonical origin is used for browser mutation-origin validation, HTTPS-only cookie classification, and OIDC callback construction.

The recommended deployment-level setting is:

```yaml
environment:
  PUBLIC_BASE_URL: https://download.example.com
```

The equivalent persisted setting is **Public DownloadPulse Base URL** in the **OpenID Connect** card under **Settings → Authentication** (shown on a Server installation in the Advanced presentation). `PUBLIC_BASE_URL` takes precedence when both are present; the UI displays the effective environment override as read-only.

Use only an HTTPS origin in `scheme://host[:port]` form, with no path, query, fragment, or credentials. Configuring an external base does not disable direct LAN access: a direct LAN request continues to be evaluated against its own Host/scheme, while a request whose Host matches the configured external authority can be recognized as the canonical HTTPS origin across an internal HTTP reverse-proxy hop.

`CORS_ORIGINS` is not a substitute for the canonical origin. CORS controls intentionally permitted cross-origin API callers; the External Base URL describes DownloadPulse's own externally reachable browser origin. DownloadPulse's CORS always allows credentials, so every origin listed is trusted with a signed-in session: list each one exactly (comma-separated `scheme://host[:port]`). `CORS_ORIGINS=*` is refused and DownloadPulse does not start with it, because a wildcard with credentials would trust every website.

## Accounts

Every sign-in resolves to one durable DownloadPulse **account** with a stable ID. An account has one of four fixed roles (**Admin**, **User**, **ReadOnly User**, **Integration**); a human account has one **username** of its own, zero or one local password, and zero or more linked OpenID Connect identities, each identified by the provider-validated `(issuer, subject)` pair. A username or an email address is never the identity: email is display information only and never links, merges or grants anything.

The username belongs to the account whatever it signs in with, and is separate from the display name the account chooses for itself. An OIDC identity's first sign-in gives its new account one from the provider's `preferred_username` (then `nickname`, `name`, `email`), varied as `name-2`, `name-3`, ... when another account holds it; later sign-ins never change it. An Admin changes it in **Edit User**; a stored password is kept and signs in under the new name only, and the account's sessions end. A local password always signs in under the account's username. Accounts from before usernames were the account's keep their local sign-in name, or otherwise take their stored display name (made unique the same way); the account sees its username, read-only, in **My Account**.

Two default accounts always exist:

- the default **Admin**, which has no password until one is set. With no authentication enabled, DownloadPulse runs as this single Admin (it is never an anonymous multi-user installation). It cannot be deleted, disabled, demoted or merged away;
- the default **Automation** Integration account, which has no API token.

Accounts are kept by the database. A backup therefore contains them, **including every local password's Argon2id verifier**, and restoring a backup is a privileged operation that replaces every account and authentication setting with the backup's. A restore is refused when its restored state would leave no enabled Admin who could sign in with the restored authentication settings; every browser session ends with a successful restore. The database wipe keeps all accounts.

### Roles

The server enforces every role on every request, including direct API calls, file downloads and the live event stream; an action nobody classified is refused.

| Role | May |
|---|---|
| **Admin** | Everything: settings, services, engines, authentication, accounts and tokens, the Activity Log, global controls (Pause All, Recover All, speed cap), executor-level actions, diagnostics, backup, restore and wipe. |
| **User** | See every transfer, its Details and Statistics; submit with Quick Add; pause, resume, retry, reprioritize and reorder any transfer; withdraw their own requests. Delete, cancel, block files or switch a source or route only when every outstanding request that work serves is their own. Delete the downloaded files with a transfer only when every request ever recorded for those files is their own, and no older record leaves that open (below). |
| **ReadOnly User** | See the Dashboard, Downloads, every transfer's Details and Statistics. Nothing else. |
| **Integration** | Bearer-token only: submit, see and withdraw its own requests, scrape `/api/metrics`. |

An OIDC identity admitted by the authorization policy that is not yet linked to an account gets a new account with the configured default role (`auth_oidc_default_role`: `user` or `readonly`). To sign in with OIDC as an Admin, run the OpenID Connect card's **Test** sign-in while signed in as that Admin: the proven identity is linked to your account. `GET /api/auth/session` returns the caller's role, capabilities and account generation; disabling an account ends its sessions and live event streams at once. Changing its role takes effect on its next request without signing it out: its sessions are re-bound to the new role and its connected browsers are told to reset.

### Requests and withdrawal

Every accepted submission records a **request** owned by the submitting account (and, for an Integration, the token that carried it), even when it lands on a transfer someone else already submitted. Withdrawing a request (`POST /api/requests/{id}/withdraw`) is idempotent; the transfer stops only when no outstanding request — its own or one consolidated into its downloads — still needs it, and then through the ordinary cancel. Completed downloads and history are never touched: a withdrawn request no longer keeps a transfer in the list, but it still keeps the downloaded files from being deleted by another User. For that, every request ever recorded for the files counts: withdrawn ones, those of accounts since disabled, deleted or merged, and those of transfers combined into this one. Where nobody's or no request is recorded, only an Admin may delete the files.

Before 1.0.19, DownloadPulse did not record which file a download had been combined with once that link ended without proof that the files were the same. A download added before the update to 1.0.19 or later that has neither a file of its own nor a proof may have lost such a link, whether it was combined, still in progress or has failed since. A download whose own link never worked cannot have, and keeps nothing; but where it was combined into another download, the name of a link that never worked still counts. As a precaution an old download keeps files of its name:

- **From a User:** a User cannot delete a file of that name if the old download is another account's. This does not end when the old download is removed. If the old download is their own, the file is kept as long as that download is still there: deleting the files is offered, and the file is then reported as kept.
- **From an Admin:** the file is kept as long as the old download is still in DownloadPulse. Once it is removed or cancelled, an Admin can delete the file.

This is a precaution, not a record: only the name (with its folder, where it has one) is compared. An unrelated file of the same name is therefore kept as well, also one downloaded long after the update. It ends for both when the old download gets a file of its own, or a proof of which file it belongs with or that it is a different one.

The protection is not complete. It also ends, although the old download may have shared the file, when the old download is linked, still without proof, to a different file of that name; when it is skipped because another of its sources was chosen; and when it was proven different from one file and then failed before it had a file of its own. In these cases a shared file can be deleted. A download added after the update never keeps a file in this way. A file that was linked under another name is not recognized. Whoever may remove a download can still remove it without its files. DownloadPulse does not restore the lost link, and Retry on the old download cannot find its former file again.

Disabling or deleting an account withdraws its outstanding requests in the same step; re-enabling it never restores them. Transfers from before this release carry one ownerless *legacy* request that only an Admin can withdraw.

## Username & Password

DownloadPulse stores the local password only as an Argon2id verifier, on the account it belongs to. The plaintext password is accepted only as transient input when setting or replacing the credential. Each signed-in person sets their own password under **My Account**: **Change Password** proves the current one first, and **Set Password** gives a first password to an account that has none, such as one that signs in through OIDC. An Admin sets other accounts' passwords under **Settings → Users & Access**. The **Username & Password** card under **Settings → Authentication** also edits the signed-in Admin's own username and password (the default Admin's in open mode); the two are applied together, only by that card's **Apply**, in one request the server validates and commits atomically: typing in either field writes nothing, a blank password keeps the stored one, and a username change is refused unless it brings a new password (a name is never re-bound to a stored password).

Browser users authenticate through the DownloadPulse login page. REST clients may use the same credentials with standard HTTP Basic authentication:

```bash
curl -u operator:'your-password' https://downloadpulse.example/api/stats
```

Every new local password (set in Settings, chosen by an Admin when creating or resetting an account, or changed by the account itself) must be at least eight characters; an existing shorter password keeps working. Failed sign-ins slow further attempts from the same network address and are counted per username, so one account's successful sign-in never clears the failures recorded against another; there is no account lockout. Proving the current password when changing your own goes through the same throttle, and the change applies only if the password is still the one just proved.

Changing or clearing an account's password ends that account's browser sessions and clears the HTTP Basic verification cache. Disabling Username & Password immediately disables HTTP Basic and invalidates password-derived browser sessions. Disabling the mechanism does not erase the stored hash unless **Clear stored password** is explicitly selected.

## OpenID Connect

DownloadPulse implements provider-neutral OpenID Connect Authorization Code flow with PKCE, state, nonce, issuer/audience validation, and server-side application sessions.

Configure at minimum:

- provider display name;
- issuer URL;
- client ID;
- client secret when required by the provider;
- scopes (normally `openid profile email`);
- canonical public base URL;
- authorization policy.

The **issuer URL is an exact OpenID Connect identifier**. Copy the issuer exactly as published by the provider, including a trailing `/` when one is present. DownloadPulse does not treat an issuer ending in `/` as equivalent to the same text without it. This is particularly relevant to providers such as authentik whose per-provider issuer commonly ends with `/`.

The public base URL must be the externally reachable HTTPS origin used by the identity provider, for example:

```text
https://downloadpulse.example
```

The callback is derived from that origin:

```text
https://downloadpulse.example/auth/oidc/callback
```

Register that exact callback URL with the identity provider.

### Authorization policy

OIDC authentication and DownloadPulse authorization are separate checks. Configure either **Allow all authenticated identities** or one or more explicit allow lists for subject, email, or group claims. Group matching uses the configured group-claim name.

Subject allow-list entries use the issuer-qualified identity form `<issuer>|<sub>`, for example `https://id.example/application/o/downloadpulse/|user-1`. This is the same stable identity stored in DownloadPulse OIDC sessions.

Email allow-list authorization requires the provider to assert `email_verified: true` for the matching address. If that claim is absent from the ID token, DownloadPulse may use the provider's UserInfo endpoint to complete it. The email address and verification status are evaluated as one claim pair from the same source; verification from UserInfo is never attached to a different email from the ID token. If the provider never supplies a verified-email claim, use subject or group authorization instead of an email allow list.

Do not enable OIDC without an authorization policy that matches the intended users.

### Lockout prevention

Enabling OIDC never silently disables a working local password.

A fresh installation that is still in intentional open mode cannot make an **unproven OIDC configuration its first and only interactive authentication mechanism**. There is no authenticated DownloadPulse session in that state from which to prove or recover a bad identity-provider configuration. Bootstrap OIDC safely in this order:

1. configure and enable **Username & Password** together with the proposed OIDC settings;
2. save the configuration and sign in with the new local password;
3. use the OpenID Connect card's **Test** button and complete the real provider flow through the externally reachable HTTPS URL;
4. confirm normal OIDC sign-in works;
5. only then disable Username & Password if OIDC-only operation is desired.

Username & Password cannot be disabled in favor of OIDC until a **real OIDC login** has completed successfully. Discovery or a configuration-only HTTP check is not sufficient.

When OIDC is already the sole interactive mechanism, security-critical OIDC changes are staged as a pending configuration. The current known-working configuration remains authoritative until the proposed settings themselves complete a successful OIDC login. If another authentication change is committed while that verification is in flight, the pending proposal is considered stale and must be verified again rather than overwriting the newer state. The successful proof is bound to the exact staged OIDC configuration before that configuration can be persisted.

Use the OpenID Connect card's **Test** button in the Authentication settings tab after entering proposed OIDC changes.

## API bearer tokens (Integration accounts)

Bearer tokens belong to **Integration** accounts. An Admin issues one with `POST /api/accounts/{id}/tokens` (a label is required); tokens use a recognizable `dp_...` format and the raw token is in that response **only**. DownloadPulse stores only a SHA-256 verifier in its database; an account may hold several labeled tokens, and several Integration accounts may exist. The default **Automation** Integration account holds no token until one is issued.

```bash
curl \
  -H 'Authorization: Bearer dp_REPLACE_WITH_TOKEN' \
  https://downloadpulse.example/api/requests
```

A token authenticates its Integration account with that account's role, and nothing more: submitting transfers, listing its own requests (`GET /api/requests`), withdrawing its own outstanding requests (`POST /api/requests/{id}/withdraw`), and reading `/api/metrics` for Prometheus scraping. It has no access to the Dashboard, Downloads, statistics, settings, diagnostics or other accounts' requests. Revoking a token (`DELETE /api/accounts/{id}/tokens/{token_id}`) or disabling its account stops it at once; revoking a token never withdraws work it submitted. There are no Admin, User or ReadOnly tokens.

> **Upgrade note.** The single global API token of earlier releases is **retired**: at the first start of this release its verifier (`api-token.json`) is removed and an *API token retired* event is recorded. It never becomes any account's credential. Issue a token for an Integration account and update every client that used the old one (including Prometheus).

When interactive authentication is enabled, request authentication precedence is:

1. valid DownloadPulse application session;
2. explicit Bearer token;
3. explicit HTTP Basic credentials;
4. unauthenticated.

A valid browser application session therefore remains authoritative even if an intermediary unexpectedly adds another authorization header.

## First-run setup

A genuinely new installation starts open: no sign-in exists until its Setup Wizard creates one, so whoever reaches it first sets it up (`services.setup_lifecycle`). Two rules keep that window to its owner (1.0.4):

- **Setup creates a sign-in.** A Server's setup creates its named Administrator, and a Standalone server's setup sets the built-in Administrator's password (`POST /api/setup/initial/password`); neither setup can finish without it. The installed desktop application, one person's and on its own computer only, sets none. Once setup is finished, the owner may still choose open mode: **My Account → Clear Password** (Standalone), or a deployment-type change.
- **Setup is not offered to the internet.** Until setup is finished, an open-mode request that may come from the internet is refused (`setup.from_internet`, HTTP 403: JSON for the API, a short page otherwise), before any other open-mode decision, the reverse-proxy bootstrap included. It may come from the internet when the transport peer is a globally routable address, or when a forwarding header (`Forwarded`'s `for=`, `X-Forwarded-For`, `X-Real-IP`, `CF-Connecting-IP`, `True-Client-IP`) names one, or names something that is not an address. Loopback, private (RFC 1918, IPv6 ULA), link-local and shared (`100.64.0.0/10`, as Tailscale uses; it also holds an ISP's carrier-grade NAT neighbours) addresses are not the internet, and neither are the 6to4 (`2002::/16`) and Teredo (`2001::/32`) transition ranges, which Python's `is_global` classifies as not global. Forwarding headers are only ever used to refuse, never to admit. Public paths (health, version, sign-in) are unaffected, and so is everything once setup is finished.

What this cannot see: a reverse proxy that passes on no forwarding header (every request then looks like the proxy's own private address), and `FORWARDED_ALLOW_IPS=*` together with a client-forged private `X-Forwarded-For`. In those deployments, finish setup before the proxy is public. An installation that finished setup before 1.0.4 without a password is unchanged: it stays as its owner left it.

## Intentional open mode

Both Username & Password and OIDC may be deliberately disabled. Moving from an authenticated deployment into no-auth mode requires explicit confirmation because the application and REST API become unrestricted.

In open mode the standalone Admin answers only at the installation's own address: its IP addresses, `localhost`, a configured HTTPS Public Base URL, and names under `.local`, `.home.arpa`, `.internal` and `.localhost`. A request naming any other host, or a missing or malformed one, is refused with `Forbidden authority`, so a web page cannot use DNS rebinding to read archive passwords, accounts, settings, backups or transfers. The same decision governs saving. A bare hostname, `.lan` or another DNS alias is not trusted, and forwarded host headers are never consulted to trust an authority (a forwarded client address can only refuse an unfinished setup: [First-run setup](#first-run-setup)). Sign-in, API tokens, the Sonarr/Radarr connections and health checks are unaffected.

DownloadPulse distinguishes intentional open mode from a broken configured authentication mechanism. A configured authentication failure must not cause the application to fail open. Likewise, an existing `config.json` that cannot be read or parsed is a startup error rather than permission to invent default/open authentication state.

## Browser sessions and CSRF

Successful local-password and OIDC browser logins both produce the same server-side DownloadPulse application-session model. Sessions have an absolute lifetime configured in the Authentication tab.

State-changing requests made through an application session require the session CSRF token. Logout is a state-changing POST and revokes the server-side session.

### The installed desktop application's window

On the installed desktop application with a password set, **closing the window to the tray ends the window's own sign-in**, so opening it again (the tray's Open, starting DownloadPulse again, a connected browser's Open DownloadPulse, the Dock on macOS) asks for the password, on Windows, macOS and Linux alike. Downloads keep running. Minimizing the window or switching to another application does not sign it out, and neither does closing it where there is no tray (Linux without one: closing asks whether to quit).

Only the window's own sign-in ends: a session signed in at the window's own address (the connection it arrived on, never anything the client sent). A browser signed in through Local Port, a browser on a server installation, API tokens and a connected browser extension's token stay signed in. The desktop supervisor asks for this over its private control channel (`lock`); no web page, browser or other program can. As the window closes, its page covers itself with a blank in the theme's own background (its mode and palette), so the window closes showing neither the page nor the sign-in form; it is hidden once the page has drawn the blank, and its sign-in then ends while it is hidden. The blank stays until the sign-in page replaces it, so whatever shows the window again (the macOS Dock included) shows the blank, then the sign-in page. Only the window's own signed-in page is blanked, never a browser's, and only the supervisor can ask for it (`blank`). If the page does not draw the blank within about a second, the window is instead hidden only once its page has gone to the sign-in page (at most 10 seconds). It is shown again only once its page is on the sign-in page: the backend takes that from the window's own page asking for the sign-in page at the window's address with the cookie of the window session that closing ended, so another program on the computer, or a web page sending a plain request to the window's port, cannot mark the window ready to be shown (it holds no such cookie). A program running as the same person that reads the window's own cookie store could still do so; such a program can read DownloadPulse's files anyway. If no page asks within two minutes of closing, the window may be shown again regardless. The page leaves nothing it showed signed in in its history or the browser's back/forward cache. On Linux a window left hidden on the sign-in page is still released after 10 minutes to free its memory, and opens again on a fresh sign-in page. With no password (open mode) there is nothing to sign out of, and closing and opening are as before.

Every new run of the desktop application starts signed out on every platform: sessions are kept only in the running backend's memory, and quitting the application ends the backend.

Same-origin EventSource connections use the normal browser session cookie. REST requests that are not browser navigation receive ordinary HTTP authentication failures rather than identity-provider HTML.

Authentication request bodies are bounded before authentication/configuration middleware can buffer them. Public login/OIDC-start state allocation and expensive password verification also have bounded admission/rate limits so unauthenticated request bursts cannot create unbounded in-process authentication work.

## Reverse proxies

For externally proxied deployments, terminate HTTPS at the public ingress and set **Public DownloadPulse Base URL** in the **OpenID Connect** card (or `PUBLIC_BASE_URL`) to the canonical external origin. Ensure the proxy preserves the normal Host/protocol information expected by the deployment and does not rewrite the registered callback path.

DownloadPulse does not independently trust an arbitrary client-supplied `X-Forwarded-Proto` header when deciding whether Password-session/login-CSRF cookies should use the HTTPS-only `__Host-` form. HTTPS is established from the ASGI request scheme after the server's trusted-proxy handling, or from the operator-configured HTTPS canonical external URL when its authority matches the request Host. This keeps secure-cookie classification tied to trusted deployment state rather than a spoofable request header.

If a non-loopback reverse proxy is expected to supply forwarded client/scheme information to Uvicorn, configure Uvicorn's `FORWARDED_ALLOW_IPS` allowlist for the actual proxy peer or proxy network. Do not use a blanket `*` trust setting on an interface reachable by untrusted clients. If forwarded client addresses are not trusted/configured, DownloadPulse safely treats the transport proxy itself as the peer for authentication throttling; this can make multiple users behind the same proxy share the per-peer budget but does not create an authentication bypass.

DownloadPulse does not require an external authentication proxy when its native Password/OIDC mechanisms are enabled. An external proxy may still be used as an additional perimeter control, but it should not be relied on to repair an intentionally misconfigured native authentication state.

## Release validation boundary

The automated test suite exercises OIDC protocol validation, state/nonce/PKCE handling, authorization policy, pending-configuration lockout protection, session behavior, HTTP Basic coexistence, bearer-token behavior, browser security boundaries, authentication admission limits, and pre-persistence proof/configuration binding with controlled test providers and responses.

Those tests do not prove a particular external identity-provider, public DNS, TLS termination, or reverse-proxy deployment. Before relying on OIDC as the sole interactive mechanism in production, complete a **Test** sign-in through the actual externally reachable HTTPS URL and configured identity provider while the known-working Password fallback is still available.

## Recovering access

If no Admin can sign in any more (a forgotten password, or an identity provider that is down or no longer maps to the Admin), recovery needs access to the computer running DownloadPulse. Stop DownloadPulse, back up `config.json`, and either:

- add `"auth_username": "<name>"` and a plaintext `"auth_password": "<new password>"`, and set `"auth_password_enabled": true`. At the next start the plaintext is converted to a verifier, installed as the **default Admin's** local credential, and removed from the file; or
- set `auth_password_enabled` and `auth_oidc_enabled` to `false`. DownloadPulse then starts open, as the default Admin, so repair authentication in **Settings → Authentication** and switch protection back on straight away.

DownloadPulse logs an error at startup whenever no enabled Admin can sign in with the enabled methods.

## Configuration-file examples

The web UI is the supported configuration surface. The following JSON fragments document the persistent representation for recovery and automation; they are not a substitute for the lockout protections in the Authentication UI/API. Local credentials are not configuration: they belong to accounts in the database.

Password only:

```json
{
  "auth_password_enabled": true,
  "auth_oidc_enabled": false,
  "auth_session_lifetime_hours": 12
}
```

OIDC plus Password fallback:

```json
{
  "auth_password_enabled": true,
  "auth_oidc_enabled": true,
  "auth_oidc_default_role": "user",
  "oidc_provider_name": "Authentik",
  "oidc_issuer_url": "https://id.example/application/o/downloadpulse/",
  "oidc_client_id": "downloadpulse",
  "oidc_client_secret": "REDACTED",
  "oidc_scopes": ["openid", "profile", "email"],
  "oidc_allow_all": false,
  "oidc_allowed_emails": ["operator@example.com"],
  "public_base_url": "https://downloadpulse.example"
}
```

Do not copy a password hash or client secret into documentation, logs, bug reports, or screenshots. Integration token verifiers are stored in the database (and therefore in backups); never place a raw bearer token in `config.json`.
