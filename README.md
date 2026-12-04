# AliExpress MCP

A self-hosted [MCP](https://modelcontextprotocol.io) server that lets an LLM
**search AliExpress and inspect product listings** — with **no API key**.

AliExpress has no official public product-search API, so this server mirrors what
the aliexpress.com web frontend does:

- **Search** — fetches the server-rendered search page
  (`/w/wholesale-<query>.html`) and pulls the product list out of the
  `_init_data_` JSON the page embeds for its own hydration. On an anti-bot
  (TMD) punish page it falls back to loading the same URL in Obscura.
- **Product detail** — tries AliExpress's internal **MTop** API
  (`acs.aliexpress.com`) first. When gated, Obscura loads the market's product
  page and calls its native MTop SDK with the observed `api`, `v`, `appKey`
  and `data`, requesting credentialed JSON instead of automatic JSONP.
  The provider SDK retains signing and token refresh. See
  [how product detail is fetched](#how-product-detail-is-fetched-and-why-a-browser).

TLS fingerprinting via [`curl_cffi`](https://github.com/lexiforest/curl_cffi)
(Chrome impersonation) is usually enough for search, which tries a plain HTTP
call first. Browser fallback uses ordinary
[Playwright](https://playwright.dev/python/) over a private loopback CDP service
owned by the serial worker, running
[Obscura v0.2.6](https://github.com/h4ckf0r0day/obscura/releases/tag/v0.2.6)
with rendering and stealth enabled. No Chromium download, Xvfb or public CDP port.

It is **read-only**: it searches and reads listings, it cannot buy.

## Tools

| Tool | Purpose |
|---|---|
| `search_aliexpress` | Keyword search with optional `sort` (`orders`, `price_asc`, `price_desc`, `newest`), `min_price` / `max_price`, and `page`. Returns products with `id`, title, price, currency, rating, orders-sold, image and URL. |
| `get_aliexpress_product` | Full record for a numeric product id **or** a full product URL: title, selected + per-variant prices, rating, review count, orders, stock, store, shipping, SKU option axes, specs and all images. Served via MTop or the browser transport (`source: "mtop"` / `"browser"`, `partial: false`). If both are unavailable it degrades to `source: "ssr+search"`, `partial: true` — title, images, url, price, rating and orders, with everything else named in `unavailable`. |

Responses are shaped as clean dicts (`{query, returned, total, items: [...]}` for
search). On an anti-bot block or a transport error the tool returns
`{"error": "..."}` rather than raising.

### Buyer session (optional, read-only)

The catalog tools need no credentials. The buyer tools answer questions about
the operator's own orders. They are off by default.

The buyer surface is available only when all three conditions are true:

- `AE_BUYER_TOOLS=enabled`
- `AE_COOKIE_JAR` points to a mounted Netscape cookie jar
- The jar contains `xman_t`

The jar is a live credential. Mount it from a read-only Secret. Do not commit it
or copy it into an image layer. At startup the server copies the jar to
`/tmp/aliexpress/cookies.txt` with mode 0600. It signs each MTop call with
`_m_h5_tk` and rotates `_m_h5_tk` and `_m_h5_tk_enc` together.

| Tool | Purpose |
| --- | --- |
| `aliexpress_session_status` | Session state, `xman_t` and `_m_h5_tk` expiry, last success, daily budget. |
| `aliexpress_list_orders` | Compact rows for `all`, `to_pay`, `processing`, `shipped`, `completed`, `deleted`. No address or payment detail. |
| `aliexpress_get_order` | One order: status, dates, store, line items, price breakdown, expected delivery, and tracking when present. No address, phone, or payment detail. |

AliExpress can cap a page independently of `page_size`, and it may ignore the
status filter for some accounts.

Every buyer failure returns one class and a short hint:

| Class | Meaning |
| --- | --- |
| `reauth_required` | `xman_t` is missing or expired, or the login redirected. Refresh the jar. |
| `challenge_required` | AliExpress wants `x5sec` / Baxia verification. This server does not solve it. |
| `rate_limited` | HTTP 429 or an MTop traffic limit. |
| `upstream_changed` | The response shape or API name changed. |
| `upstream_error` | Any other upstream failure. |

`/healthz` stays process-only. `/readyz` runs a cached authenticated order call
(10 minute TTL) and returns 503 when the session needs attention. Do not wire
`/readyz` into liveness: a stale cookie must not restart the process.

Environment:

| Variable | Default | Meaning |
| --- | --- | --- |
| `AE_BUYER_TOOLS` | `disabled` | `enabled` registers the buyer tools. |
| `AE_COOKIE_JAR` | unset | Mounted Netscape jar. No jar means no buyer tools. |
| `AE_COOKIE_JAR_COPY` | `/tmp/aliexpress/cookies.txt` | Writable live copy. |
| `AE_BUYER_READY_TTL_S` | `600` | `/readyz` and `session_status` cache seconds. |
| `AE_BUYER_DAILY_BUDGET` | `200` | Rolling 24 hour MTop call limit. |
| `AE_BUYER_MIN_GAP_S` / `AE_BUYER_MAX_GAP_S` | `0.2` / `0.8` | Random pause between calls. |
| `AE_BUYER_TIMEOUT_S` | `20` | Per-request timeout. |

Use one replica. Two processes that refresh `_m_h5_tk` at the same time can
produce `FAIL_SYS_ILLEGAL_ACCESS`.

To refresh the snapshot, log in to AliExpress in Firefox, export the
`.aliexpress.com` cookies to a Netscape jar, replace the Secret file, and
restart the pod. To revoke the session, sign out all devices in AliExpress.

### How product detail is fetched (and why a browser)

AliExpress can gate direct MTop calls with `FAIL_SYS_USER_VALIDATE` /
`RGV587_ERROR`. Detail retains three transports, cheapest first:

| # | Transport | Result |
|---|---|---|
| 1 | Direct MTop over HTTP | Tried outside the existing anti-bot cooldown |
| 2 | **Obscura** — load the page and request JSON through its native MTop SDK | Full record, `source: "browser"`, `partial: false` |
| 3 | SSR composite — product page + search results | Explicitly partial, `source: "ssr+search"`, `partial: true` |

The browser uses only parameters from the real first-party PDP request, not a
custom signer, copied token or fabricated API request. JSON avoids Obscura's
cross-origin dynamic-script credential limitation while preserving the site's
SDK bootstrap and refresh behavior. Only an explicit MTop `SUCCESS` reaches
the unchanged rich-product parser; SDK errors and timeouts retain the existing
fallback semantics.

Each attempt uses a fresh context with the configured locale, timezone,
viewport and shared `aep_usuc_f` market cookie. Routed `Accept-Language` headers
also reach Obscura's stealth HTTP client. Navigation, request observation and
SDK completion share one per-attempt deadline. Existing bounded attempts and
backoff remain; clear punish pages and HTTP 429 stop immediately.

The Docker image verifies the official render-enabled stealth archive's SHA-256
before installing both CLI and worker binaries (Linux amd64/arm64). The worker
starts CDP on an ephemeral loopback port with a 30-second startup limit, reaps
its entire process group on restart/shutdown and suppresses provider console
output, which can contain credentials. Native runtime requirements are CA
certificates, libstdc++ and glibc 2.34 (amd64) / 2.35 (arm64); Debian bookworm supplies these.

The CLI entrypoint handles SIGTERM for both HTTP and stdio, including Uvicorn's
captured-signal re-raise. Shutdown first disables restarts and stops the owned
process group (TERM, then KILL within three seconds), before draining the
browser worker. Signal handlers are installed only while `server.main()` runs
and restored afterward; embedding callers must explicitly call
`browser.shutdown()`. An uncatchable SIGKILL still requires supervisor/cgroup
cleanup.

For a local install, provision the same official binary pair together and set
`AE_OBSCURA_BINARY` to the CLI path. The default is `/opt/obscura/obscura`.

## Market (Germany / EUR by default)

Prices, currency and localisation follow the target market, set by three env
vars (defaults in **bold**):

| Env var | Default | Meaning |
|---|---|---|
| `AE_REGION` | **`DE`** | Ship-to region |
| `AE_CURRENCY` | **`EUR`** | Display currency |
| `AE_LOCALE` | **`de_DE`** | Language / localisation |
| `AE_MAX_CONCURRENT` | **`2`** | Process-wide cap on concurrent requests to AliExpress (0.1.1+). Chat agents fire several tool calls in parallel; the excess queue instead of hitting AliExpress at once, which is what trips its anti-bot (x5sec / TMD). |
| `AE_MTOP_COOLDOWN` | **`900`** | Seconds to stop attempting MTop product detail after it answers with an anti-bot challenge (0.2.0+). Without it every detail call burns four blocked round-trips before falling back. Set `0` to retry MTop on every call. |
| `AE_BROWSER_ENABLED` | **`true`** | Browser transport for product detail (0.3.0+). Set `false` to run browser-less; detail then degrades to the partial `ssr+search` record. |
| `AE_BROWSER_ATTEMPTS` | **`3`** | Attempts per lookup, each in a fresh context. AliExpress challenges a proportion of loads; a retry usually clears it. |
| `AE_BROWSER_RETRY_DELAY_S` | **`1.5`** | Pause between attempts. Retrying instantly is what the anti-bot watches for. |
| `AE_BROWSER_TIMEOUT_MS` | **`45000`** | Per-attempt navigation + SDK wall-clock budget; also sets Obscura's navigation deadline. |
| `AE_OBSCURA_BINARY` | **`/opt/obscura/obscura`** | Official render-enabled stealth CLI, alongside its `obscura-worker` binary. |
| `AE_TIMEZONE` | **`Europe/Berlin`** | Timezone the browser context impersonates; tune it when targeting a non-German market. |
| `AE_VIEWPORT_WIDTH` | **`1440`** | Browser viewport width. |
| `AE_VIEWPORT_HEIGHT` | **`900`** | Browser viewport height. |

These are pushed to AliExpress via the `aep_usuc_f` cookie (search) and the
`_lang` / `_currency` / `country` MTop params (product detail). Any market the
site supports works; it falls back to site defaults for anything it doesn't.

## Run

```bash
docker run --rm -p 8000:8000 ghcr.io/jnslmk/aliexpress-mcp:latest
# streamable-HTTP MCP endpoint: http://127.0.0.1:8000/mcp
# health:                       http://127.0.0.1:8000/healthz
```

Transport is streamable-HTTP by default (`MCP_TRANSPORT=http`, `:8000/mcp`); set
`MCP_TRANSPORT=stdio` for a classic stdio MCP server. See `.env.example`.

`/healthz` always returns `200 {"status":"ok", ...}` while the process is up —
there is no credential or hard dependency to gate on. A blocked AliExpress
upstream is a per-request condition surfaced in the tool response, not container
ill-health.

## Container image

This fork publishes no image to public GHCR. Build it for the homelab Harbor
registry:

```bash
docker build -t registry.kareem.one/mcp/aliexpress-mcp:<tag> .
docker push registry.kareem.one/mcp/aliexpress-mcp:<tag>
```

## Caveats

This talks to **undocumented** AliExpress endpoints. That is inherent to the
problem (there is no official API), but it means:

- AliExpress can change the embedded-JSON shape or the MTop signing scheme at any
  time and break extraction. Every extractor is written defensively and failures
  degrade to a clear error.
- **Datacenter IPs are challenged more aggressively than residential ones.** From
  some hosts AliExpress returns an anti-bot (`x5sec` / `RGV587` / TMD punish)
  response to *search*. Search tries the same cheap plain-HTTP call first and,
  on a TMD punish page, falls back to the browser transport loading the
  identical search URL — the same trade AliExpress applies to product detail.
  If the browser gets challenged too, or `AE_BROWSER_ENABLED=false`, the tool
  reports a block.
- **A residential IP is not immunity — volume still trips the block.** While
  developing 0.2.0 a burst of exploratory requests earned a TMD punish page on a
  residential connection that lasted well over an hour, taking `search` down with
  it. `AE_MAX_CONCURRENT` (default `2`) caps concurrency, but nothing caps your
  total rate; if you are probing, go slowly and expect a long cooldown when you
  get it wrong.
- Be a good citizen: low request volume only.

## Credits

The AliExpress access approach (MTop token bootstrap + MD5 signing, and
`_init_data_` search parsing) is ported from
[Averyy/fetchaller-mcp](https://github.com/Averyy/fetchaller-mcp) (MIT).
Transport/packaging mirror the sibling [jnslmk/ebay-mcp](https://github.com/jnslmk/ebay-mcp).

## License

MIT — see [LICENSE](LICENSE).
