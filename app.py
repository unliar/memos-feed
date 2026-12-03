#!/usr/bin/env python3
"""memos-feed — a tiny RSS 2.0 / Atom gateway for Memos.

Memos removed its built-in RSS support in v0.31.0 (commit 5b6d8f87b, PR #6243).
This service reads the public REST API with an access token and re-publishes a
user's memos as a feed, so the credentials never leave the server if you run it
yourself — or you can point it at any instance from the query string.

    GET /feed.xml?instance=https://memos.example.com&token=<access-token>

Docs: see README.md
"""

from __future__ import annotations

import hashlib
import html
import ipaddress
import logging
import os
import re
import socket
import threading
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import markdown as md
import requests
from flask import Flask, Response, jsonify, request

VERSION = "1.0.0"
USER_AGENT = f"memos-feed/{VERSION} (+https://github.com/unliar/memos-feed)"

# --------------------------------------------------------------------------- #
# Configuration (all optional — every value can also come from the query)
# --------------------------------------------------------------------------- #

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


DEFAULT_INSTANCE = os.environ.get("MEMOS_INSTANCE", "").strip()
DEFAULT_TOKEN = os.environ.get("MEMOS_TOKEN", "").strip()
DEFAULT_TITLE = os.environ.get("FEED_TITLE", "").strip()
DEFAULT_LANGUAGE = os.environ.get("FEED_LANGUAGE", "").strip()
CACHE_TTL = max(0, _env_int("CACHE_TTL_SECONDS", 60))
REQUEST_TIMEOUT = max(1, _env_int("REQUEST_TIMEOUT_SECONDS", 15))
MAX_LIMIT = max(1, _env_int("MAX_LIMIT", 200))
DEFAULT_LIMIT = min(MAX_LIMIT, max(1, _env_int("DEFAULT_LIMIT", 50)))
RATE_LIMIT = max(0, _env_int("RATE_LIMIT_PER_MINUTE", 60))
ALLOW_PRIVATE = os.environ.get("ALLOW_PRIVATE_INSTANCES", "0") == "1"
ALLOWED_INSTANCES = {
    u.strip().rstrip("/").lower()
    for u in os.environ.get("ALLOWED_INSTANCES", "").split(",")
    if u.strip()
}
# Optional gate for a public deployment: ?key=<ACCESS_KEY> or X-Api-Key header.
ACCESS_KEY = os.environ.get("ACCESS_KEY", "").strip()

MARKDOWN = md.Markdown(extensions=["fenced_code", "tables", "sane_lists", "nl2br"])

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False

if os.environ.get("TRUST_PROXY", "1") == "1":
    from werkzeug.middleware.proxy_fix import ProxyFix

    # One reverse proxy in front (traefik / nginx / cloudflared): honour XFF so
    # rate limiting sees real clients instead of the proxy's address.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

class FeedError(Exception):
    """An error that is safe to show to the caller (never contains the token)."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def normalize_instance(raw: str) -> str:
    """Validate an instance URL and return it without a trailing slash."""
    raw = (raw or "").strip()
    if not raw:
        raise FeedError("missing 'instance' parameter (e.g. https://memos.example.com)")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise FeedError("'instance' must be an http(s) URL")
    if not parsed.hostname:
        raise FeedError("'instance' is not a valid URL")
    if parsed.username or parsed.password:
        raise FeedError("'instance' must not contain credentials")
    if parsed.scheme == "http" and not ALLOW_PRIVATE:
        raise FeedError("'instance' must use https (set ALLOW_PRIVATE_INSTANCES=1 for http)")

    netloc = parsed.hostname
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    url = urlunparse((parsed.scheme, netloc, parsed.path.rstrip("/"), "", "", ""))
    url = url.rstrip("/")

    if ALLOWED_INSTANCES and url.lower() not in ALLOWED_INSTANCES:
        raise FeedError("this instance is not allowed by the server policy", 403)
    if not ALLOW_PRIVATE:
        guard_public_host(parsed.hostname)
    return url


def guard_public_host(host: str) -> None:
    """Refuse loopback / private / link-local targets (basic SSRF guard)."""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise FeedError("cannot resolve the 'instance' host", 400) from None
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise FeedError(
                "the 'instance' host resolves to a private address; "
                "set ALLOW_PRIVATE_INSTANCES=1 to allow self-hosted instances",
                403,
            )


def parse_params() -> dict[str, Any]:
    args = request.args
    instance = args.get("instance") or args.get("instance_url") or args.get("instanceUrl") or DEFAULT_INSTANCE
    token = args.get("token") or args.get("access_token") or DEFAULT_TOKEN
    if not token:
        header = request.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
    if not token:
        token = request.headers.get("X-Memos-Token", "").strip()
    if not token:
        raise FeedError("missing 'token' parameter (a Memos access token)")

    try:
        limit = int(args.get("limit", DEFAULT_LIMIT))
    except ValueError:
        raise FeedError("'limit' must be an integer") from None
    limit = max(1, min(limit, MAX_LIMIT))

    path_fmt = "atom" if request.path.rstrip("/").endswith("atom.xml") else "rss"
    fmt = (args.get("format") or path_fmt).lower()
    if fmt not in ("rss", "atom"):
        raise FeedError("'format' must be rss or atom")

    tag = (args.get("tag") or "").strip().lstrip("#")
    space = (args.get("space") or "").strip()
    visibility = (args.get("visibility") or "").strip().upper()

    # Everything written by one account: "users/abc" or just "abc".
    creator = (args.get("creator") or args.get("user") or "").strip()
    if creator.startswith("users/"):
        creator = creator[6:]
    if creator and not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", creator):
        raise FeedError("'creator' contains unsupported characters")

    if tag and not re.fullmatch(r"[\w\-./\u4e00-\u9fff]{1,64}", tag):
        raise FeedError("'tag' contains unsupported characters")
    if space and not re.fullmatch(r"[\w\-./]{1,128}", space):
        raise FeedError("'space' contains unsupported characters")
    if visibility and visibility not in ("PRIVATE", "PROTECTED", "PUBLIC", "SPACE"):
        raise FeedError("'visibility' must be PRIVATE, PROTECTED, PUBLIC or SPACE")

    lang = (args.get("lang") or DEFAULT_LANGUAGE).strip()
    if lang and not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", lang):
        raise FeedError("'lang' must be a language tag such as zh-CN or en")

    return {
        "instance": normalize_instance(instance),
        "token": token,
        "limit": limit,
        "format": "atom" if fmt == "atom" else "rss",
        "tag": tag,
        "space": space,
        "visibility": visibility,
        "creator": creator,
        "title": (args.get("title") or DEFAULT_TITLE).strip(),
        "lang": lang,
    }


def build_filter(creator: str, tag: str, space: str, visibility: str) -> str:
    """Build the CEL filter understood by ListMemos (v0.31+ / 26.x)."""
    parts = ["parent == null"]
    if creator:
        parts.append(f'creator == "users/{creator}"')
    if tag:
        escaped = tag.replace("\\", "\\\\").replace('"', '\\"')
        parts.append(f'"{escaped}" in tags')
    if space:
        escaped = space.replace("\\", "\\\\").replace('"', '\\"')
        ref = escaped if escaped.startswith("spaces/") else f"spaces/{escaped}"
        parts.append(f'space == "{ref}"')
    if visibility:
        parts.append(f'visibility == "{visibility}"')
    return " && ".join(parts)


def fetch_memos(instance: str, token: str, filter_expr: str, limit: int) -> list[dict]:
    params = {"pageSize": str(limit), "filter": filter_expr, "orderBy": "create_time desc"}
    url = f"{instance}/api/memos?{urlencode(params)}"
    try:
        resp = requests.get(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            timeout=REQUEST_TIMEOUT,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise FeedError(f"cannot reach the instance ({type(exc).__name__})", 502) from None

    if resp.status_code in (401, 403):
        raise FeedError("the instance rejected the token (401/403)", 401)
    if resp.status_code == 404:
        raise FeedError("the instance has no /api/memos endpoint — Memos v0.31+ required", 502)
    if resp.status_code >= 400:
        raise FeedError(f"the instance returned HTTP {resp.status_code}", 502)
    try:
        payload = resp.json()
    except ValueError:
        raise FeedError("the instance returned a non-JSON response", 502) from None
    memos = payload.get("memos") or []
    if not isinstance(memos, list):
        raise FeedError("unexpected response shape from the instance", 502)
    return memos[:limit]


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #

def parse_time(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    raw = value.replace("Z", "+00:00")
    raw = re.sub(r"(\.\d{6})\d+", r"\1", raw)  # trim nanoseconds
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return datetime.now(timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def cdata(text: str) -> str:
    return "<![CDATA[" + text.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def esc(text: str) -> str:
    return html.escape(text, quote=True)


def memo_uid(memo: dict) -> str:
    name = memo.get("name", "")
    return name.split("/", 1)[1] if "/" in name else name


def strip_markdown(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[`*_>#]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def item_title(memo: dict) -> str:
    prop = memo.get("property") or {}
    title = (prop.get("title") or "").strip()
    if not title:
        snippet = strip_markdown(memo.get("snippet") or memo.get("content") or "")
        title = snippet[:80].rstrip() or "Untitled memo"
    return title


def item_summary(memo: dict) -> str:
    """Plain-text teaser for <description>; the full HTML goes in content:encoded."""
    text = strip_markdown(memo.get("snippet") or memo.get("content") or "")
    return text[:280]


_author_cache: dict[str, tuple[dict, float]] = {}


def memo_author_uid(memo: dict) -> str:
    creator = memo.get("creator") or ""
    return creator.split("/", 1)[1] if "/" in creator else creator


def resolve_author(instance: str, token: str, uid: str) -> dict:
    """Resolve a creator's display name (cached); fall back to the uid."""
    if not uid:
        return {}
    key = f"{instance}\x00{uid}"
    hit = _author_cache.get(key)
    if hit and hit[1] > time.time():
        return hit[0]

    author = {"name": uid}
    ttl = 300
    try:
        resp = requests.get(
            f"{instance}/api/users/{uid}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            timeout=REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        if resp.status_code == 200:
            data = resp.json()
            author["name"] = data.get("displayName") or data.get("username") or uid
            if data.get("avatarUrl"):
                author["avatar"] = data["avatarUrl"]
            ttl = 3600
    except Exception:  # never fail a feed because the profile lookup failed
        pass

    if len(_author_cache) > 256:
        _author_cache.clear()
    _author_cache[key] = (author, time.time() + ttl)
    return author


def render_html(content: str) -> str:
    try:
        return MARKDOWN.reset().convert(content or "")
    except Exception:  # never fail a whole feed on one bad memo
        return f"<pre>{esc(content or '')}</pre>"


def render_rss(feed_title: str, instance: str, self_url: str, memos: list[dict],
               authors: dict[str, dict], lang: str = "") -> str:
    items: list[str] = []
    for memo in memos:
        uid = memo_uid(memo)
        link = f"{instance}/memos/{uid}"
        published = parse_time(memo.get("createTime") or memo.get("updateTime"))
        updated = parse_time(memo.get("updateTime") or memo.get("createTime"))
        body = render_html(memo.get("content") or "")
        author = authors.get(memo_author_uid(memo), {})
        author_name = author.get("name", "")
        author_xml = ""
        if author_name:
            author_xml = (
                f"      <dc:creator>{esc(author_name)}</dc:creator>\n"
                f"      <atom:author><atom:name>{esc(author_name)}</atom:name></atom:author>\n"
            )
        categories = "".join(
            f"      <category>{esc(tag)}</category>\n" for tag in (memo.get("tags") or [])
        )
        items.append(
            "    <item>\n"
            f"      <title>{esc(item_title(memo))}</title>\n"
            f"      <link>{esc(link)}</link>\n"
            f'      <guid isPermaLink="false">{esc(link)}</guid>\n'
            f"      <pubDate>{published.strftime('%a, %d %b %Y %H:%M:%S %z')}</pubDate>\n"
            f"      <dc:date>{updated.strftime('%Y-%m-%dT%H:%M:%SZ')}</dc:date>\n"
            + author_xml
            + categories
            + f"      <description>{esc(item_summary(memo))}</description>\n"
            f"      <content:encoded>{cdata(body)}</content:encoded>\n"
            "    </item>"
        )
    last_build = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S %z")
    channel_author = ""
    names = sorted({a.get("name") for a in authors.values() if a.get("name")})
    if len(names) == 1:
        name = esc(names[0])
        channel_author = (
            f"    <dc:creator>{name}</dc:creator>\n"
            f"    <atom:author><atom:name>{name}</atom:name></atom:author>\n"
        )
    language = f"    <language>{esc(lang)}</language>\n" if lang else ""
    ttl = f"    <ttl>{max(1, CACHE_TTL // 60)}</ttl>\n"
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{esc(feed_title)}</title>\n"
        f"    <link>{esc(instance)}</link>\n"
        f"    <description>{esc(feed_title)} — powered by memos-feed</description>\n"
        f"    <generator>memos-feed {VERSION}</generator>\n"
        f"    <lastBuildDate>{last_build}</lastBuildDate>\n"
        + language
        + "    <docs>https://www.rssboard.org/rss-specification</docs>\n"
        + ttl
        + f'    <atom:link href="{esc(self_url)}" rel="self" type="application/rss+xml"/>\n'
        f'    <atom:link href="{esc(instance)}" rel="alternate" type="text/html"/>\n'
        + channel_author
        + ("\n".join(items) + "\n" if items else "")
        + "  </channel>\n"
        "</rss>\n"
    )


def render_atom(feed_title: str, instance: str, self_url: str, memos: list[dict],
                authors: dict[str, dict], lang: str = "") -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries: list[str] = []
    for memo in memos:
        uid = memo_uid(memo)
        link = f"{instance}/memos/{uid}"
        published = parse_time(memo.get("createTime") or memo.get("updateTime"))
        updated = parse_time(memo.get("updateTime") or memo.get("createTime"))
        body = render_html(memo.get("content") or "")
        author = authors.get(memo_author_uid(memo), {})
        author_xml = ""
        if author.get("name"):
            author_xml = f"    <author><name>{esc(author['name'])}</name></author>\n"
        categories = "".join(
            f'    <category term="{esc(tag)}"/>\n' for tag in (memo.get("tags") or [])
        )
        entries.append(
            "  <entry>\n"
            f"    <title>{esc(item_title(memo))}</title>\n"
            f'    <link href="{esc(link)}" rel="alternate" type="text/html"/>\n'
            f"    <id>{esc(link)}</id>\n"
            f"    <published>{published.strftime('%Y-%m-%dT%H:%M:%SZ')}</published>\n"
            f"    <updated>{updated.strftime('%Y-%m-%dT%H:%M:%SZ')}</updated>\n"
            + author_xml
            + categories
            + f'    <summary type="text">{esc(item_summary(memo))}</summary>\n'
            + f'    <content type="html">{esc(body)}</content>\n'
            "  </entry>"
        )
    feed_author = ""
    names = sorted({a.get("name") for a in authors.values() if a.get("name")})
    if len(names) == 1:
        feed_author = f"  <author><name>{esc(names[0])}</name></author>\n"
    lang_attr = f' xml:lang="{esc(lang)}"' if lang else ""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<feed xmlns="http://www.w3.org/2005/Atom"{lang_attr}>\n'
        f"  <title>{esc(feed_title)}</title>\n"
        f"  <id>{esc(instance)}</id>\n"
        f'  <link href="{esc(instance)}" rel="alternate" type="text/html"/>\n'
        f'  <link href="{esc(self_url)}" rel="self" type="application/atom+xml"/>\n'
        f"  <updated>{now}</updated>\n"
        + feed_author
        + f"  <generator uri=\"https://github.com/unliar/memos-feed\">memos-feed {VERSION}</generator>\n"
        + ("\n".join(entries) + "\n" if entries else "")
        + "</feed>\n"
    )


# --------------------------------------------------------------------------- #
# Cache + rate limit
# --------------------------------------------------------------------------- #

_cache: dict[str, tuple[str, float]] = {}
_cache_lock = threading.Lock()
_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def cache_get(key: str) -> str | None:
    if CACHE_TTL <= 0:
        return None
    with _cache_lock:
        hit = _cache.get(key)
        if not hit:
            return None
        body, expires = hit
        if expires < time.time():
            _cache.pop(key, None)
            return None
        return body


def cache_put(key: str, body: str) -> None:
    if CACHE_TTL <= 0:
        return
    with _cache_lock:
        if len(_cache) > 512:  # keep the process small on tiny nodes
            _cache.clear()
        _cache[key] = (body, time.time() + CACHE_TTL)


def rate_limited(ip: str) -> bool:
    if RATE_LIMIT <= 0:
        return False
    now = time.time()
    with _hits_lock:
        bucket = [t for t in _hits.get(ip, []) if now - t < 60]
        bucket.append(now)
        _hits[ip] = bucket
        if len(_hits) > 4096:
            _hits.clear()
        return len(bucket) > RATE_LIMIT


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #

def self_url() -> str:
    """Current URL without the token / key, for <atom:link rel="self">."""
    kept = [(k, v) for k, v in parse_qsl(request.query_string.decode(), keep_blank_values=True)
            if k not in ("token", "access_token", "key", "api_key")]
    query = f"?{urlencode(kept)}" if kept else ""
    return f"{request.base_url}{query}"


def check_access_key() -> None:
    if not ACCESS_KEY:
        return
    given = request.args.get("key") or request.args.get("api_key") or request.headers.get("X-Api-Key", "")
    import hmac

    if not hmac.compare_digest(given, ACCESS_KEY):
        raise FeedError("invalid or missing key", 401)


def build_feed() -> Response:
    check_access_key()
    if rate_limited(request.remote_addr or "unknown"):
        raise FeedError("too many requests, slow down", 429)

    params = parse_params()
    filter_expr = build_filter(
        params["creator"], params["tag"], params["space"], params["visibility"]
    )
    cache_key = hashlib.sha256(
        "\x00".join(
            [
                params["instance"],
                hashlib.sha256(params["token"].encode()).hexdigest(),
                filter_expr,
                str(params["limit"]),
                params["format"],
                params["title"],
                params["lang"],
            ]
        ).encode()
    ).hexdigest()

    body = cache_get(cache_key)
    if body is None:
        memos = fetch_memos(params["instance"], params["token"], filter_expr, params["limit"])
        authors = {
            uid: resolve_author(params["instance"], params["token"], uid)
            for uid in {memo_author_uid(m) for m in memos if memo_author_uid(m)}
        }
        host = urlparse(params["instance"]).hostname or "memos"
        feed_title = params["title"] or f"Memos · {host}"
        render = render_atom if params["format"] == "atom" else render_rss
        body = render(
            feed_title, params["instance"], self_url(), memos, authors, params["lang"]
        )
        cache_put(cache_key, body)

    etag = '"' + hashlib.sha256(body.encode()).hexdigest()[:32] + '"'
    if request.headers.get("If-None-Match") == etag:
        return Response(status=304, headers={"ETag": etag})

    mimetype = "application/atom+xml; charset=utf-8" if params["format"] == "atom" else "application/rss+xml; charset=utf-8"
    return Response(
        body,
        mimetype=mimetype,
        headers={
            "ETag": etag,
            "Cache-Control": f"public, max-age={CACHE_TTL if CACHE_TTL else 0}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/feed.xml")
@app.get("/rss.xml")
@app.get("/rss")
@app.get("/feed")
@app.get("/atom.xml")
def feed() -> Response:
    return build_feed()


@app.get("/healthz")
def healthz() -> Response:
    return jsonify({"ok": True, "version": VERSION})


@app.errorhandler(FeedError)
def handle_feed_error(err: FeedError) -> Response:
    response = jsonify({"error": err.message})
    response.status_code = err.status
    return response


@app.get("/")
def index() -> Response:
    return Response(LANDING_HTML.replace("{{VERSION}}", VERSION).replace("{{ALLOW_PRIVATE}}", "1" if ALLOW_PRIVATE else "0"),
                    mimetype="text/html; charset=utf-8")


LANDING_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>memos-feed</title>
<style>
  :root { color-scheme: light dark; --fg:#111; --bg:#fff; --muted:#666; --line:#e5e5e5; --accent:#3b82f6; }
  @media (prefers-color-scheme: dark) { :root { --fg:#eee; --bg:#16181c; --muted:#9aa0a6; --line:#2c3038; } }
  * { box-sizing: border-box; }
  body { margin:0; padding:40px 20px; background:var(--bg); color:var(--fg); font:15px/1.6 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif; }
  main { max-width: 640px; margin: 0 auto; }
  h1 { font-size: 22px; margin: 0 0 6px; }
  p.sub { color: var(--muted); margin: 0 0 24px; }
  label { display:block; font-size:13px; color:var(--muted); margin:12px 0 4px; }
  input { width:100%; padding:9px 11px; font:inherit; color:inherit; background:transparent; border:1px solid var(--line); border-radius:8px; }
  input:focus { outline:2px solid var(--accent); outline-offset:1px; border-color:transparent; }
  button { margin-top:18px; padding:9px 16px; font:inherit; color:#fff; background:var(--accent); border:0; border-radius:8px; cursor:pointer; }
  code, pre { font-family: ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12.5px; }
  pre { background:rgba(127,127,127,.1); padding:12px; border-radius:8px; overflow-x:auto; white-space:pre-wrap; word-break:break-all; }
  .hint { color:var(--muted); font-size:12.5px; margin-top:10px; }
  a { color: var(--accent); }
</style>
</head>
<body>
<main>
  <h1>memos-feed <span style="font-size:13px;color:var(--muted)">v{{VERSION}}</span></h1>
  <p class="sub">RSS / Atom for <a href="https://github.com/usememos/memos">Memos</a> v0.31+ — the feed
  upstream removed in PR&nbsp;#6243. Nothing is stored; tokens are used per request.</p>
  <label for="instance">Memos instance URL</label>
  <input id="instance" placeholder="https://memos.example.com" autocomplete="url">
  <label for="token">Access token</label>
  <input id="token" placeholder="Memos → Settings → Access tokens" autocomplete="off">
  <label for="creator">Only this user (optional)</label>
  <input id="creator" placeholder="username or user uid">
  <label for="tag">Only this tag (optional)</label>
  <input id="tag" placeholder="life">
  <label for="limit">Max items (optional)</label>
  <input id="limit" type="number" min="1" max="200" placeholder="50">
  <button onclick="build()">Build feed URL</button>
  <pre id="out">Your feed URL appears here.</pre>
  <p class="hint">Add it to FreshRSS / Miniflux / Feedly / NetNewsWire. Prefer not to put the token in a URL?
  Send it as <code>Authorization: Bearer …</code> and drop <code>token=</code>.</p>
</main>
<script>
function build() {
  var p = new URLSearchParams();
  var i = document.getElementById('instance').value.trim();
  var t = document.getElementById('token').value.trim();
  var c = document.getElementById('creator').value.trim();
  var g = document.getElementById('tag').value.trim();
  var l = document.getElementById('limit').value.trim();
  if (i) p.set('instance', i);
  if (t) p.set('token', t);
  if (c) p.set('creator', c);
  if (g) p.set('tag', g);
  if (l) p.set('limit', l);
  document.getElementById('out').textContent = location.origin + '/feed.xml?' + p.toString();
}
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# Logging: never let the token reach the logs (Werkzeug logs the query string)
# --------------------------------------------------------------------------- #

class _RedactQuery(logging.Filter):
    """Strip query strings from log records (Werkzeug logs the full request line)."""

    @staticmethod
    def _scrub(value: str) -> str:
        if "?" not in value:
            return value
        if not re.search(r"(?:token|access_token|key|api_key)=", value):
            return value
        return value.split("?", 1)[0] + "?<redacted>"

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._scrub(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                self._scrub(a) if isinstance(a, str) else a for a in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                k: (self._scrub(v) if isinstance(v, str) else v) for k, v in record.args.items()
            }
        return True


logging.getLogger("werkzeug").addFilter(_RedactQuery())


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=_env_int("PORT", 8080))
