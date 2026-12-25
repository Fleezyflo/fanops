# Meta Graph credentials — rotation & ops runbook

FanOps uses the **Meta Graph API** for one thing: Meta's Hashtag Search, which says how active a hashtag is on Instagram.
**Publishing and metrics go through Zernio.** With a lapsed Graph token the search in Safari measures alone.

`fanops doctor` asks Meta about the current `META_GRAPH_TOKEN` (one `GET /me`, no Hashtag Search quota) and FAILs
when Meta refuses it; nothing about a refusal is stored, so a newly pasted token passes at once.

## The two credential kinds

| | What | Secret? | Where it lives |
|---|---|---|---|
| **IG user id** | the IG Business account id (`META_IG_USER_ID`) | No (like a Zernio account id) | `.env` |
| **Access token** | the Graph token (`META_GRAPH_TOKEN`) | **Yes — write-only** | the OS keychain, **never** echoed/logged/returned |

## Mint a never-expiring token (the live setup)

A user token belongs to a person's login and dies at ~60 days. A **system user** belongs to the business, so its
token lives until it is revoked. Live since 2026-12-21: business portfolio *mark makmouly* owns the FanOps Publisher
app and has system user `fanops-graph` (FanOps Publisher, the Fan Ops Page and the @markmakmouly IG account
assigned). Business settings → System users → `fanops-graph` → **Generate token** → FanOps Publisher → expiry
**Never** → `instagram_basic` + `instagram_manage_insights`. Meta's Access Token Debugger shows Expires: Never.

## Mint a long-lived user token (fallback)

Meta short-lived tokens last ~1 hour; long-lived ones last ~60 days and must be re-minted before they lapse.

1. In the Meta App (developers.facebook.com → your app), confirm the token grants **`instagram_basic`** and that the app
   has the *Instagram Public Content Access* App-Review feature, which Hashtag Search requires.
2. Get a short-lived **User** token from the Graph API Explorer (or your login flow) for the IG-linked user.
3. Exchange it for a long-lived token:
   `GET https://graph.facebook.com/v21.0/oauth/access_token?grant_type=fb_exchange_token&client_id=<APP_ID>&client_secret=<APP_SECRET>&fb_exchange_token=<SHORT_LIVED_TOKEN>`
   → the response `access_token` is the long-lived token (~60 days).
4. (Optional) Derive a **never-expiring Page token** from the long-lived User token via `GET /me/accounts`.

## Set it in FanOps

- **Access token** (secret): OS keychain — see [CONFIG.md](CONFIG.md) § Secrets storage (`META_GRAPH_TOKEN`).
- **IG user id** (non-secret): `META_IG_USER_ID` in `.env`.
- Restart the Studio/daemon after rotating so a fresh `Config` reloads creds.

## After rotating

Run `fanops doctor`: *Instagram tag activity source* passes once Meta accepts the new token.

The token value never appears in doctor output, logs, or any ActionResult.
