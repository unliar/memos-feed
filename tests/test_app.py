import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as feed  # noqa: E402


MEMOS = [
    {
        "name": "memos/abc123",
        "content": "# Hello world\n\nSome **bold** text & <tag>",
        "createTime": "2026-12-01T08:30:00.123456789Z",
        "updateTime": "2026-12-01T09:00:00Z",
        "visibility": "PRIVATE",
        "creator": "users/alice",
        "tags": ["life"],
        "snippet": "Hello world Some bold text",
        "property": {"title": "Hello world"},
    },
    {
        "name": "memos/def456",
        "content": "no heading here",
        "createTime": "2026-11-30T01:02:03Z",
        "updateTime": "2026-11-30T01:02:03Z",
        "visibility": "PRIVATE",
        "creator": "users/alice",
        "tags": [],
        "snippet": "no heading here",
        "property": {},
    },
]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(feed, "ALLOW_PRIVATE", True)
    monkeypatch.setattr(feed, "CACHE_TTL", 0)
    monkeypatch.setattr(feed, "RATE_LIMIT", 0)
    monkeypatch.setattr(feed, "ACCESS_KEY", "")
    monkeypatch.setattr(feed, "ALLOWED_INSTANCES", set())
    monkeypatch.setattr(feed, "resolve_author", lambda *a, **k: {"name": "Alice"})
    feed._author_cache.clear()
    feed._cache.clear()
    feed.app.config.update(TESTING=True)
    return feed.app.test_client()


@pytest.fixture
def upstream(monkeypatch):
    calls = {}

    def fake(instance, token, filter_expr, limit):
        calls["instance"] = instance
        calls["token"] = token
        calls["filter"] = filter_expr
        calls["limit"] = limit
        return MEMOS[:limit]

    monkeypatch.setattr(feed, "fetch_memos", fake)
    return calls


def test_missing_instance(client):
    resp = client.get("/feed.xml?token=t")
    assert resp.status_code == 400
    assert "instance" in resp.get_json()["error"]


def test_missing_token(client):
    resp = client.get("/feed.xml?instance=https://m.example.com")
    assert resp.status_code == 400
    assert "token" in resp.get_json()["error"]


def test_rss_feed(client, upstream):
    resp = client.get("/feed.xml?instance=https://m.example.com&token=t")
    assert resp.status_code == 200
    assert resp.mimetype == "application/rss+xml"
    body = resp.get_data(as_text=True)
    assert '<rss version="2.0"' in body
    assert "<title>Hello world</title>" in body
    assert "https://m.example.com/memos/abc123" in body
    # markdown rendered, wrapped in CDATA
    assert "<strong>bold</strong>" in body
    assert "<![CDATA[" in body
    # falls back to the snippet when there is no heading
    assert "<title>no heading here</title>" in body
    assert upstream["limit"] == 50


def test_filter_is_cel(client, upstream):
    client.get("/feed.xml?instance=https://m.example.com&token=t&tag=life&space=team&visibility=private")
    assert (
        upstream["filter"]
        == 'parent == null && "life" in tags && space == "spaces/team" && visibility == "PRIVATE"'
    )


def test_atom_format(client, upstream):
    resp = client.get("/atom.xml?instance=https://m.example.com&token=TESTTOKEN&limit=1")
    body = resp.get_data(as_text=True)
    assert resp.mimetype == "application/atom+xml"
    assert '<feed xmlns="http://www.w3.org/2005/Atom">' in body
    assert body.count("<entry>") == 1
    assert upstream["limit"] == 1


def test_etag_and_304(client, upstream):
    first = client.get("/feed.xml?instance=https://m.example.com&token=t")
    etag = first.headers["ETag"]
    second = client.get(
        "/feed.xml?instance=https://m.example.com&token=t", headers={"If-None-Match": etag}
    )
    assert second.status_code == 304
    assert second.headers["ETag"] == etag


def test_token_from_header(client, upstream):
    resp = client.get(
        "/feed.xml?instance=https://m.example.com", headers={"Authorization": "Bearer secret"}
    )
    assert resp.status_code == 200
    assert upstream["token"] == "secret"


def test_private_host_is_blocked(client, monkeypatch):
    monkeypatch.setattr(feed, "ALLOW_PRIVATE", False)
    resp = client.get("/feed.xml?instance=https://127.0.0.1&token=t")
    assert resp.status_code == 403
    assert "private address" in resp.get_json()["error"]


def test_https_required(client, monkeypatch):
    monkeypatch.setattr(feed, "ALLOW_PRIVATE", False)
    resp = client.get("/feed.xml?instance=http://m.example.com&token=t")
    assert resp.status_code == 400
    assert "https" in resp.get_json()["error"]


def test_instance_allowlist(client, monkeypatch):
    monkeypatch.setattr(feed, "ALLOWED_INSTANCES", {"https://memos.example.com"})
    resp = client.get("/feed.xml?instance=https://other.example.com&token=t")
    assert resp.status_code == 403


def test_invalid_visibility(client, upstream):
    resp = client.get("/feed.xml?instance=https://m.example.com&token=t&visibility=SHHH")
    assert resp.status_code == 400


def test_access_key_gate(client, upstream, monkeypatch):
    monkeypatch.setattr(feed, "ACCESS_KEY", "sesame")
    assert client.get("/feed.xml?instance=https://m.example.com&token=t").status_code == 401
    assert client.get("/feed.xml?instance=https://m.example.com&token=t&key=sesame").status_code == 200


def test_cache_serves_second_call(client, upstream, monkeypatch):
    monkeypatch.setattr(feed, "CACHE_TTL", 60)
    feed._cache.clear()
    hits = []
    original = feed.fetch_memos

    def counting(*args, **kwargs):
        hits.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(feed, "fetch_memos", counting)
    url = "/feed.xml?instance=https://m.example.com&token=t"
    client.get(url)
    client.get(url)
    assert len(hits) == 1


def test_token_never_leaks_into_response(client, upstream):
    resp = client.get("/feed.xml?instance=https://m.example.com&token=supersecret")
    assert resp.status_code == 200
    assert "supersecret" not in resp.get_data(as_text=True)
    assert "supersecret" not in resp.headers["ETag"]



def test_creator_filter(client, upstream):
    client.get("/feed.xml?instance=https://m.example.com&token=t&creator=users/alice")
    assert 'creator == "users/alice"' in upstream["filter"]



def test_spec_fields(client, upstream):
    rss = client.get("/feed.xml?instance=https://m.example.com&token=t&lang=zh-CN").get_data(as_text=True)
    assert "<language>zh-CN</language>" in rss
    assert "<ttl>" in rss
    assert "<docs>https://www.rssboard.org/rss-specification</docs>" in rss
    assert '<atom:link href="https://m.example.com" rel="alternate" type="text/html"/>' in rss
    assert "<category>life</category>" in rss
    assert "<dc:date>" in rss
    # description is a plain-text teaser, the HTML lives in content:encoded
    assert "<![CDATA[<h1>" in rss


def test_atom_spec_fields(client, upstream):
    atom = client.get("/atom.xml?instance=https://m.example.com&token=t&lang=zh-CN").get_data(as_text=True)
    assert 'xml:lang="zh-CN"' in atom
    assert '<category term="life"/>' in atom
    assert "<published>" in atom
    assert '<summary type="text">' in atom
    assert 'rel="alternate"' in atom


def test_author_is_rendered(client, upstream):
    rss = client.get("/feed.xml?instance=https://m.example.com&token=t").get_data(as_text=True)
    assert "<dc:creator>Alice</dc:creator>" in rss
    assert "<atom:author><atom:name>Alice</atom:name></atom:author>" in rss

    atom = client.get("/atom.xml?instance=https://m.example.com&token=t").get_data(as_text=True)
    assert "<author><name>Alice</name></author>" in atom


def test_invalid_creator(client, upstream):
    resp = client.get("/feed.xml?instance=https://m.example.com&token=t&creator=bad/name")
    assert resp.status_code == 400


def test_unknown_params_are_ignored(client, upstream):
    resp = client.get("/feed.xml?instance=https://m.example.com&token=t&uid=memos/abc123")
    assert resp.status_code == 200
    assert "memos/" not in upstream["filter"]


def test_landing_page(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "memos-feed" in resp.get_data(as_text=True)


def test_log_filter_redacts_token():
    record = logging.LogRecord("werkzeug", logging.INFO, __file__, 1, "%s - - [%s]", ("GET /feed.xml?instance=x&token=secret", "2026-12-03"), None)
    assert feed._RedactQuery().filter(record) is True
    rendered = record.getMessage()
    assert "secret" not in rendered
    assert "<redacted>" in rendered
