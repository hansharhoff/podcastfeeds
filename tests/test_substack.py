"""Truncation detection for the Substack post API (ep. 243 feedback).

A logged-out / expired session still gets HTTP 200 with a truncated body_html
that carries no paywall CTA, so `is_paywalled` alone misses it. The API's
`wordcount` field reports the FULL post length — comparing it against the
words actually delivered is the reliable signal (observed 2026-07-21:
slowboring delivered ~60 words vs wordcount 1301; noahpinion ~1300 vs 3878).
"""
import asyncio

from app.substack import _delivered_words, post_from_api


def _html(words: int) -> str:
    return "<p>" + " ".join(f"w{i}" for i in range(words)) + "</p>"


def test_delivered_words_counts_text_not_markup():
    assert _delivered_words("<p>one two</p><div>three</div>") == 3
    assert _delivered_words("") == 0


def test_free_post_is_accessible_regardless_of_wordcount():
    post = post_from_api({"title": "t", "body_html": _html(50),
                          "audience": "everyone", "wordcount": 900})
    assert post["accessible"] is True


def test_paid_post_truncated_body_is_not_accessible():
    # ep-243 shape: paid post, ~34% of the full wordcount delivered, no CTA.
    post = post_from_api({"title": "t", "body_html": _html(1300),
                          "audience": "only_paid", "wordcount": 3878})
    assert post["accessible"] is False


def test_paid_post_stub_is_not_accessible():
    # slowboring ep-267 shape: 60 words delivered vs wordcount 1301.
    post = post_from_api({"title": "t", "body_html": _html(60),
                          "audience": "only_paid", "wordcount": 1301})
    assert post["accessible"] is False


def test_paid_post_full_body_is_accessible():
    post = post_from_api({"title": "t", "body_html": _html(1250),
                          "audience": "only_paid", "wordcount": 1301})
    assert post["accessible"] is True


def test_paid_post_without_wordcount_falls_back_to_paywall_text():
    # No wordcount signal and no CTA in the body -> treated as accessible
    # (the pre-existing behaviour for API responses lacking wordcount).
    post = post_from_api({"title": "t", "body_html": _html(500),
                          "audience": "only_paid"})
    assert post["accessible"] is True


def test_post_from_api_carries_wordcount_for_provenance():
    post = post_from_api({"title": "t", "body_html": _html(60),
                          "audience": "only_paid", "wordcount": 1301})
    assert post["wordcount"] == 1301
    assert post["delivered_words"] == 60


# ── by-id host routing: entitlement honoring is host-dependent — the
#    publication subdomain honors web/Stripe-billed subs only; the
#    substack.com host also honors reader-app-billed ones (noahpinion,
#    2026-07-24). Billing type is not detectable up front, so fetch_post
#    consults substack.com/api/v1/posts/by-id/{id} for EVERY paid post
#    (routing by `audience`, never by the truncation heuristic) and the
#    fuller delivered body wins. ──

def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _fake_api(subdomain_json, by_id_json, calls=None):
    async def fake_api(url, cookie_url=None):
        if calls is not None:
            calls.append(url)
        if "/posts/by-id/" in url:
            return by_id_json
        return subdomain_json

    return fake_api


def test_fetch_post_uses_by_id_for_truncated_paid_body(monkeypatch):
    from app import substack
    monkeypatch.setattr(substack, "_api_json", _fake_api(
        {"title": "t", "body_html": _html(1261),
         "audience": "only_paid", "wordcount": 3878, "id": 99},
        {"post": {"title": "t", "body_html": _html(3900),
                  "audience": "only_paid", "wordcount": 3878, "id": 99}}))
    post = _run(substack.fetch_post("noahpinion", "some-post"))
    assert post["accessible"] is True
    assert post["delivered_words"] == 3900


def test_fetch_post_keeps_truncated_when_by_id_also_truncated(monkeypatch):
    from app import substack
    monkeypatch.setattr(substack, "_api_json", _fake_api(
        {"title": "t", "body_html": _html(1261),
         "audience": "only_paid", "wordcount": 3878, "id": 99},
        {"post": {"title": "t", "body_html": _html(1261),
                  "audience": "only_paid", "wordcount": 3878, "id": 99}}))
    post = _run(substack.fetch_post("noahpinion", "some-post"))
    assert post["accessible"] is False


def test_fetch_post_consults_by_id_even_when_subdomain_body_is_full(monkeypatch):
    # Routing must not depend on the truncation verdict: a full subdomain
    # body still consults the by-id host, and stays the result when by-id
    # is not fuller (e.g. a per-publication session the substack.com host
    # cookie does not carry).
    from app import substack
    calls: list = []
    monkeypatch.setattr(substack, "_api_json", _fake_api(
        {"title": "t", "body_html": _html(1290),
         "audience": "only_paid", "wordcount": 1301, "id": 99},
        {"post": {"title": "t", "body_html": _html(60),
                  "audience": "only_paid", "wordcount": 1301, "id": 99}},
        calls))
    post = _run(substack.fetch_post("phillipspobrien", "some-post"))
    assert post["accessible"] is True
    assert post["delivered_words"] == 1290
    assert any("/posts/by-id/99" in url for url in calls)


def test_fetch_post_by_id_wins_when_missing_wordcount_hides_truncation(monkeypatch):
    # The pre-2026-07-25 trigger gap: no wordcount + no CTA judged a
    # truncated preview accessible, so the by-id host was never consulted.
    # audience-based routing fetches it anyway and the fuller body wins.
    from app import substack
    monkeypatch.setattr(substack, "is_paywalled", lambda body, html: False)
    monkeypatch.setattr(substack, "_api_json", _fake_api(
        {"title": "t", "body_html": _html(600),
         "audience": "only_paid", "id": 99},
        {"post": {"title": "t", "body_html": _html(2000),
                  "audience": "only_paid", "id": 99}}))
    post = _run(substack.fetch_post("noahpinion", "some-post"))
    assert post["delivered_words"] == 2000


def test_fetch_post_free_post_never_consults_by_id(monkeypatch):
    from app import substack
    calls: list = []
    monkeypatch.setattr(substack, "_api_json", _fake_api(
        {"title": "t", "body_html": _html(500),
         "audience": "everyone", "wordcount": 500, "id": 99},
        None, calls))
    post = _run(substack.fetch_post("phillipspobrien", "some-post"))
    assert post["accessible"] is True
    assert not any("/posts/by-id/" in url for url in calls)


def test_fetch_post_survives_by_id_request_failure(monkeypatch):
    from app import substack
    monkeypatch.setattr(substack, "_api_json", _fake_api(
        {"title": "t", "body_html": _html(1290),
         "audience": "only_paid", "wordcount": 1301, "id": 99},
        None))
    post = _run(substack.fetch_post("phillipspobrien", "some-post"))
    assert post["accessible"] is True
    assert post["delivered_words"] == 1290


# ── ep 312 defer-loop (2026-07-25): a FULL paid body that happens to embed a
#    subscribe-CTA block tripped is_paywalled and deferred forever. When the
#    API provides wordcount, it alone decides; the text heuristic is only a
#    fallback for responses without wordcount. ──

def test_full_paid_body_with_embedded_cta_is_accessible(monkeypatch):
    from app import substack
    monkeypatch.setattr(substack, "is_paywalled", lambda body, html: True)
    post = substack.post_from_api({"title": "t", "body_html": _html(1866),
                                   "audience": "only_paid", "wordcount": 1830})
    assert post["accessible"] is True


def test_no_wordcount_still_falls_back_to_paywall_text(monkeypatch):
    from app import substack
    monkeypatch.setattr(substack, "is_paywalled", lambda body, html: True)
    post = substack.post_from_api({"title": "t", "body_html": _html(500),
                                   "audience": "only_paid"})
    assert post["accessible"] is False


# ── a link followed OUT of a social post into Substack must use the post API,
#    not the generic fetch: the cookie-aware path is the only one that returns
#    the full body of a paid essay (found reviewing the ep-253 link-following
#    fix, 2026-07-28; a tweet pointing at a paid post came back as a preview). ──

def test_substack_ref_from_url_matches_post_urls():
    from app.substack import substack_ref_from_url
    assert substack_ref_from_url(
        "https://noahpinion.substack.com/p/some-essay") == ("noahpinion", "some-essay")
    assert substack_ref_from_url(
        "https://www.noahpinion.substack.com/p/some-essay/") == ("noahpinion", "some-essay")


def test_substack_ref_from_url_ignores_non_posts_and_other_hosts():
    from app.substack import substack_ref_from_url
    assert substack_ref_from_url("https://noahpinion.substack.com/archive") is None
    assert substack_ref_from_url("https://www.slowboring.com/p/essay") is None
    assert substack_ref_from_url("https://substack.com/p/essay") is None
    assert substack_ref_from_url("not a url") is None


# ── bylines: a publication's posts are not all by its owner (Slow Boring is
#    often Halina Bennet, not Matthew Yglesias) ──────────────────────────────

def test_bylines_come_from_published_bylines():
    post = post_from_api({"title": "t", "body_html": _html(50),
                          "publishedBylines": [{"name": "Halina Bennet"}]})
    assert post["bylines"] == ["Halina Bennet"]


def test_bylines_keep_order_and_drop_blanks_and_duplicates():
    post = post_from_api({"title": "t", "body_html": _html(50),
                          "publishedBylines": [{"name": " Ramez Naam "}, {"name": ""},
                                               {}, {"name": "Noah Smith"},
                                               {"name": "Ramez Naam"}]})
    assert post["bylines"] == ["Ramez Naam", "Noah Smith"]


def test_bylines_missing_or_malformed_is_empty():
    assert post_from_api({"title": "t", "body_html": _html(50)})["bylines"] == []
    assert post_from_api({"title": "t", "body_html": _html(50),
                          "publishedBylines": "nope"})["bylines"] == []


def test_fetch_post_keeps_the_byline_when_the_fuller_body_has_none(monkeypatch):
    from app import substack
    monkeypatch.setattr(substack, "_api_json", _fake_api(
        {"title": "t", "body_html": _html(1261), "audience": "only_paid",
         "wordcount": 3878, "id": 99,
         "publishedBylines": [{"name": "Halina Bennet"}]},
        {"post": {"title": "t", "body_html": _html(3900),
                  "audience": "only_paid", "wordcount": 3878, "id": 99}}))
    post = _run(substack.fetch_post("slowboring", "some-post"))
    assert post["delivered_words"] == 3900
    assert post["bylines"] == ["Halina Bennet"]


# ── bylines through the real pipeline ───────────────────────────────────────

def _render_substack_post(monkeypatch, bylines):
    from app import db, ingest
    from app.config import SourceDef
    from app.db import Episode

    calls = []

    async def fake_fetch_post(sub, slug):
        body = "".join(f"<p>Paragraph {i} about housing policy and zoning.</p>"
                       for i in range(40))
        return {"title": "The dream of Blue Texas", "body_html": body,
                "cover_image": "", "audience": "everyone", "accessible": True,
                "wordcount": 300, "delivered_words": 300, "bylines": bylines}

    async def fake_synthesize(script, **kw):
        calls.append(script)
        return "sb.mp3", 100, 60

    async def fake_blocks(blocks, **kw):
        calls.append("\n\n".join(b["text"] for b in blocks))
        return "sb.mp3", 100, 60

    monkeypatch.setattr(ingest, "fetch_post", fake_fetch_post)
    monkeypatch.setattr(ingest, "synthesize", fake_synthesize)
    monkeypatch.setattr(ingest, "synthesize_blocks", fake_blocks)
    source = SourceDef(slug="sb-test", name="Slow Boring", type="rss",
                       url="https://slowboring.substack.com/feed",
                       language="en", voice="en-US-GuyNeural")
    link = f"https://slowboring.substack.com/p/blue-texas-{len(bylines)}"
    with db.session() as s:
        ep = Episode(source_slug=source.slug, guid=link, title="x", link=link)
        s.add(ep)
        s.commit()
        s.refresh(ep)
        ep_id = ep.id
    _run(ingest.process_episode(ep_id, source))
    with db.session() as s:
        return s.get(Episode, ep_id), calls


def test_pipeline_speaks_and_shows_the_byline(monkeypatch):
    import json

    ep, calls = _render_substack_post(monkeypatch, ["Halina Bennet"])
    assert ep.status == "ready", ep.error
    assert calls[-1].startswith("The dream of Blue Texas. By Halina Bennet, from Slow Boring, ")
    assert "By Halina Bennet" in ep.description.split("</p>")[0]
    assert json.loads(ep.provenance)["bylines"] == ["Halina Bennet"]


def test_pipeline_without_byline_keeps_the_old_intro(monkeypatch):
    ep, calls = _render_substack_post(monkeypatch, [])
    assert ep.status == "ready", ep.error
    assert calls[-1].startswith("The dream of Blue Texas. From Slow Boring, ")
    assert "By " not in ep.description.split("</p>")[0]


# ── a generous free preview is still a preview: SemiAnalysis gives away 74-95%
#    of its paid posts, which clears the truncation ratio (2026-12-26) ────────

def _paid_post(delivered: int, wordcount: int, audience: str = "only_paid") -> dict:
    return post_from_api({"title": "t", "body_html": _html(delivered),
                          "audience": audience, "wordcount": wordcount})


def test_long_preview_from_an_unpaid_source_is_not_the_full_post():
    from app.substack import is_full_post
    assert is_full_post(_paid_post(950, 1000), paid=False) is False


def test_same_delivery_from_a_paid_source_is_the_full_post():
    from app.substack import is_full_post
    assert is_full_post(_paid_post(950, 1000), paid=True) is True


def test_truncated_post_from_a_paid_source_is_still_not_full():
    from app.substack import is_full_post
    assert is_full_post(_paid_post(300, 1000), paid=True) is False


def test_posts_open_to_free_readers_are_full_without_a_paid_sub():
    from app.substack import is_full_post
    assert is_full_post(_paid_post(1000, 1000, "everyone"), paid=False) is True
    assert is_full_post(_paid_post(1000, 1000, "only_free"), paid=False) is True
