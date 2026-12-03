# memos-feed

[![ci](https://github.com/unliar/memos-feed/actions/workflows/ci.yml/badge.svg)](https://github.com/unliar/memos-feed/actions/workflows/ci.yml)
[![docker](https://github.com/unliar/memos-feed/actions/workflows/docker.yml/badge.svg)](https://github.com/unliar/memos-feed/actions/workflows/docker.yml)
[![ghcr](https://img.shields.io/badge/ghcr.io-unliar%2Fmemos--feed-blue)](https://github.com/unliar/memos-feed/pkgs/container/memos-feed)

A tiny, stateless **RSS 2.0 / Atom gateway for [Memos](https://github.com/usememos/memos)**.

Memos **removed its built-in RSS support** in `v0.31.0` (commit
[`5b6d8f87b`](https://github.com/usememos/memos/commit/5b6d8f87b), PR #6243) along with the
`/u/:username/rss.xml` and `/explore/rss.xml` routes. This service gives you a feed back by
reading the public REST API (`GET /api/memos`) with an access token.

```text
https://your-host/feed.xml?instance=https://memos.example.com&token=YOUR_TOKEN
```

- **Stateless** — nothing is written to disk. The token lives in memory for one request plus a 60 s cache entry.
- **Per-request instance** — one deployment can serve any number of Memos instances (`?instance=…`).
- **Filters** — by tag, space, visibility; RSS or Atom; item limit.
- **Author fields** — every item carries `<dc:creator>` / `<atom:author>` with the member's display name
  (looked up once per hour via `/api/users/<uid>`, falls back to the uid).
- **Polite to upstream** — in-process cache + `ETag` / `304 Not Modified`, so an aggressive reader doesn't hammer Memos.
- **One Python file**, no database.

## Quick start

```bash
docker run -d --name memos-feed -p 8080:8080 \
  -e ALLOW_PRIVATE_INSTANCES=1 \
  ghcr.io/unliar/memos-feed:latest
```

Open <http://localhost:8080> for a form that builds your feed URL, then paste the result into
FreshRSS / Miniflux / Feedly / NetNewsWire / Reeder / Thunderbird.

### docker compose

```yaml
services:
  memos-feed:
    image: ghcr.io/unliar/memos-feed:latest
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      MEMOS_INSTANCE: https://memos.example.com   # optional default
      MEMOS_TOKEN: ${MEMOS_TOKEN}                 # optional default, keep it in .env
      CACHE_TTL_SECONDS: "60"
```

### Kubernetes

`deploy/k8s.yaml` is a Deployment + NodePort + probes, sized for a small cluster:

```bash
kubectl apply -f deploy/k8s.yaml
```

## Getting a token

In Memos: **Settings → Access tokens → Create**, then copy the value. The token inherits your
account's permissions, so the feed shows exactly what *you* can read — including your own
private memos. Treat it like a password.

> **URL vs header.** `?token=` is the easy way to feed a reader that can't send headers, but
> URLs end up in proxy/CDN access logs and shell history. If your reader supports it, send
> `Authorization: Bearer YOUR_TOKEN` instead and leave `token=` out of the URL. memos-feed
> itself never logs query strings and never echoes the token in an error message.

## URL reference

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `instance` | yes¹ | `MEMOS_INSTANCE` | Base URL of the Memos instance, e.g. `https://memos.example.com` |
| `token` | yes¹ | `MEMOS_TOKEN` | Memos access token (or send `Authorization: Bearer …` / `X-Memos-Token`) |
| `creator` | no | — | Only memos written by this account (`username`/user uid, or `users/<uid>`) |
| `tag` | no | — | Only memos carrying this tag (`work`, or `#work`) |
| `space` | no | — | Only memos in this space (`spaces/<uid>` or just `<uid>`) |
| `visibility` | no | all | `PRIVATE`, `PROTECTED`, `PUBLIC` or `SPACE` |
| `limit` | no | `50` (max `200`) | Number of items |
| `format` | no | `rss` | `rss` or `atom` |
| `title` | no | `Memos · <host>` | Feed title shown by the reader |
| `lang` | no | `FEED_LANGUAGE` | Language tag (`zh-CN`, `en`) → RSS `<language>` / Atom `xml:lang` |
| `key` | no | — | Only when the server sets `ACCESS_KEY` (public deployments) |

¹ can be supplied by the environment instead, so a self-hosted deployment can use a bare
`/feed.xml` URL.

Paths `/feed.xml`, `/rss.xml`, `/rss`, `/feed` and `/atom.xml` all work. `GET /healthz` returns
`{"ok": true, "version": "…"}`.

### What's in the feed

Each item carries a stable `<guid isPermaLink="false">` (the memo permalink — memo uids never
change, so editing a memo updates the existing entry instead of duplicating it), `<pubDate>`,
`<dc:date>` (last update), `<dc:creator>` + `<atom:author>` with the member's display name, and
one `<category>` per tag. `<description>` is a plain-text teaser; the rendered Markdown lives in
`<content:encoded>`.

The channel adds `<language>`, `<docs>`, `<ttl>` (derived from the cache TTL), `<lastBuildDate>`
and `atom:link rel="self"` / `rel="alternate"`. Atom output mirrors this with `<published>`,
`<updated>`, `<summary>`, `<category term>` and `rel="alternate"` links.

### Examples

```bash
# everything the token can see
curl 'https://feed.example.com/feed.xml?instance=https://memos.example.com&token=YOUR_TOKEN'

# only #life, newest 20, Atom
curl 'https://feed.example.com/atom.xml?instance=https://memos.example.com&token=YOUR_TOKEN'

# everything one account wrote
curl 'https://feed.example.com/feed.xml?instance=https://memos.example.com&token=YOUR_TOKEN&creator=alice'

# token via header instead of the URL
curl -H 'Authorization: Bearer YOUR_TOKEN' \
  'https://feed.example.com/feed.xml?instance=https://memos.example.com'
```

## Configuration

| Env | Default | Meaning |
|---|---|---|
| `MEMOS_INSTANCE` | — | Default instance URL |
| `MEMOS_TOKEN` | — | Default token |
| `FEED_TITLE` | — | Default feed title |
| `FEED_LANGUAGE` | — | Default language tag for `<language>` / `xml:lang` |
| `CACHE_TTL_SECONDS` | `60` | In-process cache TTL; `0` disables |
| `DEFAULT_LIMIT` | `50` | Default item count |
| `MAX_LIMIT` | `200` | Upper bound for `?limit=` |
| `REQUEST_TIMEOUT_SECONDS` | `15` | Upstream timeout |
| `RATE_LIMIT_PER_MINUTE` | `60` | Per-client-IP limit; `0` disables |
| `ALLOW_PRIVATE_INSTANCES` | `0` | Allow `http://` and private/loopback targets |
| `ALLOWED_INSTANCES` | — | Comma-separated allowlist of instance URLs |
| `ACCESS_KEY` | — | Require `?key=` / `X-Api-Key` on feed requests |
| `TRUST_PROXY` | `1` | Honour `X-Forwarded-For` from one reverse proxy |
| `PORT` | `8080` | Port for `python app.py` |

## Running it as a public service

`?instance=` means the server fetches a URL chosen by the caller, which is an SSRF-shaped
feature. The defaults are the safe ones:

- **Only `https://`** unless `ALLOW_PRIVATE_INSTANCES=1`
- **Private / loopback / link-local / reserved addresses are refused** — checked after DNS
  resolution, so `localhost.your-dns.com` doesn't sneak through
- **`ALLOWED_INSTANCES`** pins the deployment to specific instances
- **`ACCESS_KEY`** keeps random visitors off a public deployment
- **Rate limiting** per client IP (in-memory, per process)
- Redirects are not followed and only JSON is accepted from upstream

If you're hosting for yourself, keep it behind your VPN / Tailscale and set
`ALLOW_PRIVATE_INSTANCES=1` if Memos is on the LAN over plain HTTP.

## Compatibility

| Memos version | Works? | Notes |
|---|---|---|
| `26.x` (date-based releases) | ✅ | `GET /api/memos`, CEL `filter`, `Authorization: Bearer` |
| `v0.31.0` and newer | ✅ | Same REST/Connect surface |
| `v0.30.x` and older | ❌ | Still on `/api/v1` with a different auth flow — use the built-in RSS instead |

The service talks to the API only; there is no frontend scraping, so a UI restyle never breaks
the feed.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python app.py                     # http://127.0.0.1:8080
pytest -q                         # offline, no network needed
```

Tests stub the upstream with `monkeypatch`, so they run offline and never touch a real token.

## License

MIT — see [LICENSE](LICENSE). Not affiliated with the Memos project.
