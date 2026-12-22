# Usage readings

The service reads provider credentials on the proxy host and returns quota data only.
Run its tests with `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s usage -v`.

## Claude

OAuth accounts read `/api/oauth/usage?cedar_ember=1&skip_spend=1` with Claude CLI headers.
The service reads Fable from the scoped weekly meter in `limits`.
An absent Fable meter produces no Fable window.

Setup tokens use one Fable request with a one-token output limit.
Its response headers report Session, Weekly, and Fable usage.
Quota headers remain usable when the request returns HTTP 429.
This request spends quota and can open a session, so setup accounts remain manual.
`POST /v1/usage/<id>?probe=haiku` sends a Haiku probe instead.
Haiku responses omit the Fable header, so that reading has Session and Weekly only.
Orebyte uses it because it refreshes on every open; Vault keeps the Fable probe.
A refresh inside the ten-second floor reuses the cache only when it asks for the same probe.

## Antigravity

Antigravity accounts run T3's installed `antigravity usage --json` binary against a throwaway copy of the profile's `antigravity-oauth-token`, so T3's own login file is never mutated.
Each window carries its `group` (`Gemini` or `Claude & GPT`), ordered Session (5h) before Weekly, and unused 100% buckets return `resetAt: null`.
Antigravity accounts are excluded from `/v1/t3`.

## T3 Code

`/v1/t3` answers as a CLIProxyAPI hub, because T3 Code draws bars only for hub accounts.
Add it in T3 as a hub with any management key; the caller's Tailscale identity is what grants access.
It lists every account whose login is not disabled and serves only their usage reads, never a token or a reset.
Reads share the 60-second cache, and send the Fable probe for a setup account when its last Fable reading is older than that.
Turn off T3's provider health interval, or T3 calls this address every five minutes while it is in use.

## Response fields

An account can set `fable_included_until` to an ISO timestamp in the account configuration.
Its Fable window carries that timestamp as optional `expiresAt`, in epoch milliseconds.
The collector omits the window after expiry.
Clients must also hide expired windows from cached readings.
Accounts without this setting have no promotional expiry.
No scheduled cleanup is needed.

The optional `resetGrants` object contains `grants` and `fetchedAt`.
Each grant reports its ID, label, remaining count, start, expiry, pause state, and current usability.
Fable grants are identified by the usage they restore, because their upstream type can also be `full`.
Clients exclude expired and future grants from current counts and retain their expiry details.
Paused grants remain held but cannot be used.
An empty inventory means zero resets; an absent inventory means unavailable.
Setup tokens cannot read this inventory.

These endpoints display inventory only and never redeem a reset.
