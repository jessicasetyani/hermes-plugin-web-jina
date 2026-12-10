# web-jina — Jina Search + Reader native backend for Hermes Agent

Makes Jina AI a first-class `web.backend` for Hermes Agent
(`web_search` + `web_extract`). Built as a tested fallback/alternative
to `web-you` — switch any time by changing one config line.

- Search: `GET {search_base}/search?q={query}&num={n}` (`Accept: application/json`)
- Extract: `GET {reader_base}/{url}` (Bearer key) → markdown
- Docs: <https://jina.ai/reader> (entry: <https://s.jina.ai/docs>, <https://r.jina.ai/docs>)

> The `?q=` form without a path (`{search_base}/?q=...`) is **not** a valid
> s.jina.ai route — the OpenAPI exposes `/{q}` and `/search`. This provider
> calls `/search`.

Known traits (22 Sep 2026 benchmark, re-measured 10 Dec 2026): search is slow
(2.6s – 22.8s observed for the same operator within one hour; median ~4s,
tail 26s) but thorough; every search request bills from 10,000 tokens
(measured 19.7k and 20.6k) and Reader output is token-counted. The provider
forwards `description` snippets only (not the per-hit `content`, measured
~40 KB/hit) to keep cost down.

## v1.5.1 — multiplexed-gateway fix

On a multiplexed gateway (one process serving several profiles), a
`ThreadPoolExecutor` worker has **no profile secret scope bound**. `get_provider_env()`
then raises `UnscopedSecretError` *before* its `.env` fallback is reached — which is how
`_reader_base()` / `_search_base()` broke `web_extract` even though the key was set.

- New `_optional_env(name, default)`: catches only the scoped-secret error and degrades to
  the hardcoded default. Used for `JINA_SEARCH_BASE_URL` and `JINA_READER_BASE_URL` —
  optional overrides must never fail a call.
- `_api_key()` stays **strict**: a scoped miss on a credential still refuses, so a broken
  key never silently turns into "no key configured".
- The API-key lookup happens in the caller thread (scope intact) before the pool starts;
  only the base-URL lookups run inside workers.

## v1.5.0 tuning (10 Dec 2026)

Measured against the live API, not modelled:

| Change | Measured effect |
|---|---|
| `extract()` fans out across URLs (bounded pool of 4) | 4 URLs: 13.6s → 9.3s cold, 13.6s → 5.0s warm (2.7×) |
| Thin/challenge recovery: fresh re-fetch (`X-No-Cache`), then `X-Engine: browser` | iso.org/standard/27001: 454-char cached challenge → 8,733 chars on fresh fetch |
| `blocked_by_bot_wall` classification (after the fresh re-fetch) | peraturan.bpk.go.id: reported as bot wall instead of "too thin" |
| One keep-alive `httpx.Client` (was a new TLS handshake per call) | removed per-call connection setup |
| `429` honours `Retry-After`; `5xx`/transport retry once with backoff + jitter | was: one blind `sleep(3)` on 429, no `5xx` retry |
| Connect/read timeouts split (10s / 45–90s) | a dead route fails in ~10s instead of a flat 60s |
| `X-Retain-Images: none` by default | fewer tokens; pass `retain_images=True` to keep images |
| Per-search token log line (`Jina search tokens=… hits=…`) | token burn visible per call |

Recovery ladder order matters: a Cloudflare challenge can be served from
Jina's **cache** while the live page is fine, so the fresh re-fetch runs
*before* a bot-wall verdict. Only a challenge that survives the fresh fetch
is treated as a real wall — and then Jina is not retried again.

## Fallback chain (v1.5.0)

```
web_search / web_extract
        |
        v
   Jina (primary)  --fails: 401/402/429/5xx/timeout, bot wall, too thin-->
        |
        v
   You.com (`web-you` plugin, keyed)   <-- fallback #1, inside this provider
        |  result annotated fallback_from=jina (+ jina_error on extract)
        v
   Hermes keyless ring (exa/parallel/firecrawl/keenable)  <-- fallback #2,
        |  only when this provider returns the ORIGINAL Jina error
        v
   hard error
```

- The You.com rung requires the `web-you` plugin **enabled** and `YDC_API_KEY`
  set; disable the plugin to remove the rung entirely.
- Order matters: returning You.com's response means Hermes' own one-shot
  keyless rescue does not fire. If You.com fails too, the original Jina error
  is returned so the ring can still catch the call.
- Verified 10 Dec 2026: with Jina forced unreachable, `web_search` returned
  You.com hits tagged `fallback_from: jina`, and `web_extract` on a
  Cloudflare-walled JDIH BPK page returned the actual statute text
  (`metadata.fallback_from` + `metadata.jina_error`), 2.2s.

## Limits worth knowing

| Limit | Value |
|---|---|
| `s.jina.ai` (search) | 100 RPM (free-key tier) |
| `r.jina.ai` (reader) | 500 RPM (free-key tier) |
| New key balance | 10M tokens, one-time |
| Search cost | ~20k tokens per call measured → ~500 searches per 10M |
| Reader cost | counted on output length |

Token balance, not RPM, is the real ceiling — check it in the Jina dashboard
under API Key & Billing.

## Install

```bash
hermes plugins install jessicasetyani/hermes-plugin-web-jina --enable
```

Dashboard (Nous-cloud): install from this repo URL via the plugin UI,
approve capability consent, then restart gateway + dashboard.

## Configure

```bash
# required — BWS (key name JINA_API_KEY) or ~/.hermes/.env
JINA_API_KEY=...

# optional overrides (only if Jina moves hosts)
JINA_SEARCH_BASE_URL=https://s.jina.ai
JINA_READER_BASE_URL=https://r.jina.ai
```

Two base vars (not one) because Jina runs two distinct services on two
hosts — unlike You.com's single host.

Switch backend (either direction, one line):

```bash
hermes config set web.backend jina   # or: you
```

Takes effect on next session (restart gateway + dashboard on cloud).

Pair it with `web.keyless_rescue: true` (Hermes default, off in some installs):
a failed Jina call is then retried once on the keyless free-tier ring and the
result is annotated with `rescued_from` / `backend_error`. Keep
`web.keyless_fallback: false` when source provenance matters — the keyless ring
otherwise picks the vendor for you when no backend is configured.

## Verify

```bash
hermes plugins doctor "web/jina"   # macOS/Linux, local category layout
hermes plugins doctor web-jina     # Windows (uses the manifest ID)
# Note: `plugins list` shows the manifest ID ("web-jina").
# On macOS/Linux, doctor expects the path key ("web/jina"); on Windows it is the reverse.
```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `429` bursts | Search 100 RPM / Reader 500 RPM | Built-in retry honours `Retry-After`; space out bulk calls |
| `blocked_by_bot_wall` | Target serves a Cloudflare/anti-bot challenge even on a fresh fetch | Rung #1 (You.com) usually rescues it; if both fail, route through a real browser (`browser_exec`) |
| `reader too thin (N chars < 500)` | Genuinely short page after fresh fetch + browser engine | Honest failure by design — fall back, don't blind-retry |
| `no registered web search provider 'jina'` | Stale session | New session; restart gateway + dashboard on cloud |

## Versioning

Fleet installs should pin a commit SHA (see `hermes-pack.yaml`).
