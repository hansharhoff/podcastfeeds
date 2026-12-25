"""Source polling and the episode processing pipeline."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import feedparser
import httpx
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from . import db, monitor
from .config import MEDIA_DIR, PIPELINE_VERSION, SourceDef, load_config, pick_voice
from .courses import (
    course_intro,
    course_meta,
    course_outro,
    course_show_notes,
    episode_title,
)
from .db import Episode, utcnow
from .extract import (
    _client,
    detect_language,
    dr_liveblog_html,
    extract_article,
    extract_og_image,
    extract_segments,
    fetch_html,
    fetch_image_jpeg,
    fetch_pdf,
    image_area,
    is_link_forwarding_post,
    is_paywalled,
    is_short_link,
    looks_like_boilerplate,
    mark_dialogue,
    mark_qa,
    outbound_link,
    resolve_short_link,
    segments_from_clean_html,
    strip_html,
)
from .health import note_started
from .substack import fetch_post, is_full_post, substack_ref, substack_ref_from_url
from .summarize import (
    article_summary,
    digest_script,
    has_markdown_table,
    is_cruft_line,
    scrub_light,
    spoken_date,
    vision_analyze,
)
from .tasks import spawn
from .tts import synthesize, synthesize_blocks
from .voices import assign_voice, describer_voice, warm_speaker_voices

log = logging.getLogger("podcastfeeds")

# One TTS job at a time keeps CPU + edge-tts usage polite.
_tts_lock = asyncio.Lock()


def _entry_guid(entry) -> str:
    return entry.get("id") or entry.get("link") or entry.get("title", "")


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", title.lower())


def _is_duplicate_title(s, source_slug: str, title: str) -> bool:
    """Same story arriving via several feeds (blog + HN) under slightly
    different titles: substring match on normalized titles."""
    norm = _norm_title(title)
    if len(norm) < 6:
        return False
    recent = s.exec(
        select(Episode).where(Episode.source_slug == source_slug)
        .order_by(Episode.created_at.desc()).limit(30)  # type: ignore[union-attr]
    ).all()
    for other in recent:
        other_norm = _norm_title(other.title)
        if len(other_norm) >= 6 and (norm in other_norm or other_norm in norm):
            return True
    return False


def _entry_audio(entry) -> tuple[str, int]:
    for enc in entry.get("enclosures", []) or []:
        if (enc.get("type") or "").startswith("audio"):
            try:
                length = int(enc.get("length") or 0)
            except (TypeError, ValueError):
                length = 0
            return enc.get("href", ""), length
    return "", 0


def _substack_fetch_url(source: SourceDef, link: str) -> str:
    """Substack mirrors every post at {subdomain}.substack.com/p/{slug}. When a
    source's feed is a substack subdomain but its post links use a custom domain
    (slowboring.com etc.), fetch via the substack subdomain so the substack.com
    session cookie applies — otherwise paid posts come back paywalled."""
    feed_host = urlparse(source.url).netloc
    if not feed_host.endswith(".substack.com"):
        return link
    link_host = urlparse(link).netloc
    path = urlparse(link).path
    if link_host != feed_host and "/p/" in path:
        return f"https://{feed_host}{path}"
    return link


def _entry_text(entry) -> str:
    for content in entry.get("content", []) or []:
        if content.get("value"):
            return strip_html(content["value"])
    return strip_html(entry.get("summary", ""))


FEED_TIMEOUT = 30
FEED_RETRY_SECONDS = 10
# feedparser's own fetcher sends a Python-urllib UA; say who we are instead.
FEED_UA = "podcastfeeds/1.0 (+https://github.com/hansharhoff/podcastfeeds)"


async def _fetch_feed_bytes(url: str) -> tuple[bytes, int, str]:
    """(body, status, content-type) for a feed URL.

    feedparser.parse(url) would fetch this itself, but it does so through
    urllib with no timeout, and the previous guard set the PROCESS-GLOBAL
    socket.setdefaulttimeout under asyncio.to_thread inside asyncio.gather —
    overlapping feeds could interleave save/restore and leave it clobbered.
    Fetching here also means a failed parse can report what actually arrived.
    """
    async with _client(timeout=FEED_TIMEOUT,
                       headers={"User-Agent": FEED_UA}) as client:
        resp = await client.get(url)
        return resp.content, resp.status_code, resp.headers.get("content-type", "")


# ── Hacker News via the Algolia index ────────────────────────────────────
# hnrss.org returns an nginx 502 on roughly half of all polls (see the payload
# logged by _feed_diagnostics), which costs the once-daily digest its HN input
# every other day. Algolia is the reliable index, but it cannot express
# hnrss's "A OR B OR C": ANDing every word is the default, advancedSyntax OR
# returns nothing, and optionalWords matches almost anything — it offered "What
# Zig felt like, coming from Rust" for an AI query. So: one query per term.
#
# restrictSearchableAttributes=title because Algolia otherwise matches the URL
# and the post body (a Jemalloc release matched "GPT" on its url), and
# typoTolerance=false because three-letter terms otherwise match near-misses.
HN_ALGOLIA = "https://hn.algolia.com/api/v1/search_by_date"
HN_DEFAULT_POINTS = 150
HN_DEFAULT_DAYS = 7
HN_PER_TERM = 20


def _hn_query(url: str) -> tuple[list[str], int, int]:
    """hn://search?q=A,B&points=150&days=7 -> (terms, min points, window)."""
    q = parse_qs(urlparse(url).query)
    terms = [t.strip() for t in (q.get("q", [""])[0]).split(",") if t.strip()]
    points = int((q.get("points") or [HN_DEFAULT_POINTS])[0])
    days = int((q.get("days") or [HN_DEFAULT_DAYS])[0])
    return terms, points, days


def _hn_entry(hit: dict) -> dict:
    """One Algolia hit as a feedparser-shaped entry.

    Mirrors what hnrss put in its description, because the digest prompt reads
    these summaries and the score is the whole point of the source — it is the
    "what the knowledgeable crowd is hyping" signal, not just a headline."""
    oid = str(hit.get("objectID") or "")
    discussion = f"https://news.ycombinator.com/item?id={oid}"
    points = hit.get("points") or 0
    comments = hit.get("num_comments") or 0
    return {
        "id": f"hn:{oid}",
        # Text posts (Ask HN / Show HN) carry no url — there the thread IS the
        # content, so the discussion is the right thing to narrate.
        "link": hit.get("url") or discussion,
        "title": hit.get("title") or "",
        "summary": (f"<p>Points: {points}</p><p># Comments: {comments}</p>"
                    f'<p>Comments URL: <a href="{discussion}">{discussion}</a></p>'),
        "published_parsed": time.gmtime(hit.get("created_at_i") or 0),
    }


async def _hn_search_hits(term: str, points: int, days: int) -> list[dict]:
    since = int(time.time()) - days * 86400
    async with httpx.AsyncClient(timeout=FEED_TIMEOUT,
                                 headers={"User-Agent": FEED_UA}) as client:
        resp = await client.get(HN_ALGOLIA, params={
            "query": term,
            "tags": "story",
            "hitsPerPage": HN_PER_TERM,
            "restrictSearchableAttributes": "title",
            "typoTolerance": "false",
            "numericFilters": f"points>={points},created_at_i>{since}",
        })
        resp.raise_for_status()
        return resp.json().get("hits", []) or []


async def _fetch_hn_search(url: str):
    """Every term's newest high-scoring stories, merged newest-first."""
    terms, points, days = _hn_query(url)
    results = await asyncio.gather(
        *(_hn_search_hits(t, points, days) for t in terms),
        return_exceptions=True,
    )
    hits: dict[str, dict] = {}
    failed = 0
    for term, res in zip(terms, results, strict=False):
        if isinstance(res, Exception):
            failed += 1
            log.warning("hn search failed for %r: %s", term, res)
            continue
        for hit in res:
            hits.setdefault(str(hit.get("objectID")), hit)
    entries = [_hn_entry(h) for h in sorted(
        hits.values(), key=lambda h: h.get("created_at_i") or 0, reverse=True)]
    log.info("hn search: %d terms (%d failed) -> %d unique stories",
             len(terms), failed, len(entries))
    return feedparser.FeedParserDict(
        entries=entries, bozo=bool(terms) and failed == len(terms),
        status=200, feed=feedparser.FeedParserDict(title="Hacker News"),
    )


def _feed_diagnostics(body: bytes, status: int, ctype: str, parsed) -> str:
    """What came back, for a feed that would not parse.

    hnrss fails ~2 scheduled polls in 3 with a constant "7:2 mismatched tag"
    that no manual fetch reproduces, and parse(url) hid the response entirely.
    """
    head = body[:300].decode("utf-8", "replace").replace("\n", " ")
    parts = [f"status={status}", f"bytes={len(body)}", f"ctype={ctype!r}"]
    if parsed is not None:
        parts.append(f"err={_feed_error(parsed)}")
    parts.append(f"head={head!r}")
    return " ".join(parts)


def _feed_error(parsed) -> str:
    """The actual cause of a feed failure, not feedparser's whole result dict.

    A failed parse logged as `{'bozo': True, 'entries': [], 'feed': {}, ...}`
    buries the one useful field — the exception — behind everything else."""
    if isinstance(parsed, Exception):
        return f"{type(parsed).__name__}: {parsed}"
    exc = None
    if hasattr(parsed, "get"):
        exc = parsed.get("bozo_exception")
    if exc is not None:
        return f"{type(exc).__name__}: {exc}"
    return "no entries returned"


async def _parse_feed(url: str):
    if url.startswith("hn:"):
        return await _fetch_hn_search(url)
    body, status, ctype = await _fetch_feed_bytes(url)
    parsed = feedparser.parse(body)
    parsed.status = status
    # Transient upstream failures (hnrss 502s): one retry before giving up.
    if not parsed.entries and (parsed.bozo or status >= 500):
        log.warning("feed unparseable [%s]: %s — retrying",
                    url, _feed_diagnostics(body, status, ctype, parsed))
        await asyncio.sleep(FEED_RETRY_SECONDS)
        body, status, ctype = await _fetch_feed_bytes(url)
        parsed = feedparser.parse(body)
        parsed.status = status
        if not parsed.entries and (parsed.bozo or status >= 500):
            log.warning("feed unparseable on retry [%s]: %s",
                        url, _feed_diagnostics(body, status, ctype, parsed))
    return parsed


async def poll_rss_source(source: SourceDef) -> int:
    """Discover new entries in an rss source (possibly several feeds);
    returns number of new episodes."""
    from .summarize import matches_criteria

    urls = list(source.feed_urls())
    feeds = await asyncio.gather(
        *(_parse_feed(u) for u in urls), return_exceptions=True
    )
    entries = []
    feed_errors: list[str] = []
    for url, parsed in zip(urls, feeds, strict=True):
        if isinstance(parsed, Exception) or not getattr(parsed, "entries", None):
            feed_errors.append(f"{url}: {_feed_error(parsed)}")
            # Name the URL: a multi-feed source (ai-releases has three) logged
            # only "a feed failed", so identifying an intermittently-malformed
            # feed meant re-parsing all of them by hand (2026-08-01).
            log.warning("feed poll %s: feed failed [%s]: %s",
                        source.slug, url, _feed_error(parsed))
            continue
        # Take enough for both generation and the "keep latest N available" set.
        entries.extend(parsed.entries[: max(source.max_items_per_poll * 4, source.keep_available + 2)])
    # One working feed is enough: a multi-feed source with one dead URL still
    # produces episodes, and the dead one is in the log.
    monitor.record(f"poll:{source.slug}", len(feed_errors) < len(urls),
                   "; ".join(feed_errors))
    entries.sort(
        key=lambda e: e.get("published_parsed") or e.get("updated_parsed") or (0,),
        reverse=True,
    )
    recent = list(entries)  # newest-first snapshot, before watermark filtering

    # Watermark: only generate posts published AFTER subscription — never
    # backfill the archive. First poll seeds the watermark from the newest
    # entry and generates just that one; later polls process only entries
    # newer than the watermark, advancing it as they go.
    def _entry_dt(entry):
        t = entry.get("published_parsed") or entry.get("updated_parsed")
        return datetime(*t[:6], tzinfo=UTC) if t else None

    with db.session() as s:
        wm_iso = db.kv_get(s, f"feed_watermark:{source.slug}")
    watermark = datetime.fromisoformat(wm_iso) if wm_iso else None

    if watermark is None:
        newest_dt = next((_entry_dt(e) for e in entries if _entry_dt(e)), None)
        seed = newest_dt or utcnow()
        with db.session() as s:
            db.kv_set(s, f"feed_watermark:{source.slug}", seed.isoformat())
        # Treat the seed as the floor so the end-of-poll advance can't regress the
        # watermark below it (the seed episode may be an older filter-passing post
        # than the newest entry — otherwise everything between would backfill).
        watermark = seed
        # First subscribe: generate only the latest post that passes title_filter
        # (so the seed episode is a real ACX article, not an open thread; a real
        # HA release, not a random blog post) — never the whole archive.
        if source.title_filter:
            first = next(
                (e for e in entries if re.search(source.title_filter, e.get("title", ""))),
                None,
            )
            entries = [first] if first else []
        else:
            entries = entries[:1]
    else:
        # Keep entries newer than the watermark. Dateless entries are kept and
        # fall back to guid dedup (so a dateless feed isn't silenced forever).
        entries = [e for e in entries if _entry_dt(e) is None or _entry_dt(e) > watermark]
        # Process OLDEST-first: if a burst exceeds max_items_per_poll, the newest
        # unprocessed entries stay above the (per-entry advancing) watermark and
        # are picked up on the next poll — nothing is skipped.
        entries.sort(key=lambda e: _entry_dt(e) or watermark)

    new = 0
    max_dt = watermark
    for entry in entries:
        guid = _entry_guid(entry)
        if not guid:
            continue
        if source.title_filter and not re.search(
            source.title_filter, entry.get("title", "")
        ):
            continue
        with db.session() as s:
            exists = s.exec(
                select(Episode).where(
                    Episode.source_slug == source.slug, Episode.guid == guid
                )
            ).first()
        if exists:
            continue
        if new >= source.max_items_per_poll:
            break

        title = entry.get("title", "Untitled")
        summary = entry.get("summary", "")
        with db.session() as s:
            if _is_duplicate_title(s, source.slug, title):
                s.add(Episode(
                    source_slug=source.slug, guid=guid, title=title,
                    link=entry.get("link", ""), status="skipped",
                    description="duplicate of an existing episode (title match)",
                ))
                s.commit()
                continue
        if source.llm_filter:
            verdict = await matches_criteria(title, summary, source.llm_filter)
            if verdict is None:
                continue  # LLM down: leave unrecorded, re-check next poll
            if not verdict:
                with db.session() as s:  # record the rejection, don't re-classify
                    s.add(Episode(
                        source_slug=source.slug, guid=guid, title=title,
                        link=entry.get("link", ""), status="skipped",
                        description="filtered out by llm_filter",
                    ))
                    s.commit()
                continue

        audio_url, audio_bytes = ("", 0)
        if source.prefer_existing_audio:
            audio_url, audio_bytes = _entry_audio(entry)
        ep = Episode(
            source_slug=source.slug,
            guid=guid,
            title=title,
            description=strip_html(summary)[:1000],
            source_text=_entry_text(entry)[:60000],
            link=entry.get("link", ""),
            audio_url=audio_url,
            audio_bytes=audio_bytes,
        )
        if audio_url:  # passthrough: original audio, nothing to generate
            ep.status = "ready"
            ep.published_at = utcnow()
        try:
            with db.session() as s:
                s.add(ep)
                s.commit()
        except IntegrityError:
            # Lost a race with an overlapping poll — the row already exists.
            continue
        edt = _entry_dt(entry)
        if edt and (max_dt is None or edt > max_dt):
            max_dt = edt
        new += 1

    # Advance the watermark past everything generated this poll.
    if max_dt and (watermark is None or max_dt > watermark):
        with db.session() as s:
            db.kv_set(s, f"feed_watermark:{source.slug}", max_dt.isoformat())

    # Keep the latest N posts browsable/unskippable: record any not already an
    # episode as a 'skipped' row. (llm_filter sources excluded — their feeds are
    # firehoses where most entries aren't wanted.)
    if source.keep_available and not source.llm_filter:
        _record_available(source, recent, source.keep_available)

    await process_pending(source)
    return new


def _record_available(source: SourceDef, recent: list, keep: int) -> int:
    """Record the newest `keep` filter-passing feed entries as skipped rows (if
    not already episodes) so they show in the admin panel with an unskip button."""
    made = 0
    # Filter first, then take `keep`: slicing first meant a source whose feed is
    # mostly non-matching (ACX open threads) showed only the few matches inside
    # the first `keep` entries, not `keep` browsable ones.
    passing = [
        e for e in recent
        if not source.title_filter or re.search(source.title_filter, e.get("title", ""))
    ]
    for entry in passing[:keep]:
        guid = _entry_guid(entry)
        if not guid:
            continue
        with db.session() as s:
            if s.exec(
                select(Episode).where(
                    Episode.source_slug == source.slug, Episode.guid == guid
                )
            ).first():
                continue
            try:
                s.add(Episode(
                    source_slug=source.slug, guid=guid,
                    title=entry.get("title", "Untitled"),
                    description="available — unskip to generate",
                    source_text=_entry_text(entry)[:60000],
                    link=entry.get("link", ""), status="skipped",
                ))
                s.commit()
                made += 1
            except IntegrityError:
                s.rollback()
    return made


_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S
)
# The App Router streams the same tree as escaped Flight rows instead of one
# __NEXT_DATA__ blob. DR's front page switched around 2026-08-09 and the
# breaking poll then found nothing at all for a week, warning once per poll
# while looking otherwise healthy. Article pages are still Pages Router, so
# both shapes have to be read.
_NEXT_F_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')


def _next_flight_rows(html_text: str) -> list:
    """Every App Router Flight row that parses as JSON. Rows are `<id>:<json>`;
    module references (`4:I[...]`) parse harmlessly and carry no articles."""
    chunks = _NEXT_F_RE.findall(html_text)
    if not chunks:
        return []
    try:
        payload = "".join(json.loads(c) for c in chunks)
    except json.JSONDecodeError:
        return []
    rows = []
    for row in payload.split("\n"):
        _, sep, body = row.partition(":")
        if not sep:
            continue
        body = body.removeprefix("I")
        if body[:1] not in ("[", "{"):
            continue
        try:
            rows.append(json.loads(body))
        except json.JSONDecodeError:
            continue
    return rows


def _collect_breaking(data) -> list[dict]:
    """Walk DR's embedded data tree, returning breaking articles as
    {title, summary, urlPathId}. An article is breaking if ANY of its
    publications has breaking == true. Deduped by urlPathId."""
    found: list[dict] = []
    seen: set[str] = set()

    def walk(o) -> None:
        if isinstance(o, dict):
            pubs = o.get("publications")
            path = o.get("urlPathId")
            if o.get("title") and isinstance(pubs, list) and path:
                breaking = any(
                    p.get("breaking") for p in pubs if isinstance(p, dict)
                )
                if (breaking and isinstance(path, str)
                        and path.startswith("/nyheder") and path not in seen):
                    seen.add(path)
                    found.append({
                        "title": o["title"],
                        "summary": o.get("summary") or "",
                        "urlPathId": path,
                    })
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(data)
    return found


async def poll_breaking(source: SourceDef) -> int:
    """DR breaking news: create an episode only for articles DR itself flags
    as breaking (the `breaking` field in the front page's embedded JSON).
    Returns the number of new episodes."""
    try:
        html_text = await fetch_html(source.url)
    except Exception as exc:
        log.warning("breaking poll %s: fetch failed: %s", source.slug, exc)
        return 0

    m = _NEXT_DATA_RE.search(html_text)
    if m:
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError as exc:
            log.warning("breaking poll %s: __NEXT_DATA__ JSON parse failed: %s",
                        source.slug, exc)
            return 0
    else:
        data = _next_flight_rows(html_text)
        if not data:
            log.warning("breaking poll %s: no __NEXT_DATA__ and no Flight rows "
                        "— the page shape changed again", source.slug)
            return 0

    articles = _collect_breaking(data)
    if not articles:
        return 0

    new = 0
    for article in articles:
        if new >= source.max_items_per_poll:
            break
        guid = article["urlPathId"]
        link = "https://www.dr.dk" + guid
        with db.session() as s:
            exists = s.exec(
                select(Episode).where(
                    Episode.source_slug == source.slug, Episode.guid == guid
                )
            ).first()
        if exists:
            continue
        try:
            with db.session() as s:
                s.add(Episode(
                    source_slug=source.slug,
                    guid=guid,
                    title=article["title"],
                    description=article["summary"],
                    link=link,
                ))
                s.commit()
        except IntegrityError:
            # Lost a race with an overlapping poll — the row already exists.
            continue
        new += 1

    if new:
        log.info("breaking poll %s: %d new breaking article(s)", source.slug, new)
    await process_pending(source)
    return new


async def process_pending(source: SourceDef) -> None:
    with db.session() as s:
        pending = s.exec(
            select(Episode).where(
                Episode.source_slug == source.slug, Episode.status == "pending"
            ).order_by(Episode.created_at)
        ).all()
        ids = [e.id for e in pending]
    for ep_id in ids:
        await process_episode(ep_id, source)


def _html_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _attr(url: str) -> str:
    """Escape a URL for use inside a double-quoted HTML attribute (show notes
    are rendered by podcast-app webviews; a hostile source URL must not break
    out of the attribute)."""
    return (url.replace("&", "&amp;").replace('"', "&quot;")
            .replace("<", "&lt;").replace(">", "&gt;"))


def _source_label(source: SourceDef, link: str) -> str:
    """Human label for titles/show-notes. For the inbox, the article's domain."""
    if source.type == "inbox" and link:
        return urlparse(link).netloc.removeprefix("www.") or source.name
    return source.name


_BARE_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
_URL_TRAILING = ".,;:!?)]}'\""


def _linkify(text: str, links: list[dict] | None = None) -> str:
    """Escape `text` for show notes, turning the article's own links into <a>.

    `links` are the anchors the extractor found ({"text", "href"}): the first
    occurrence of each anchor's words gets its href. Bare http(s) URLs in the
    text are linked too, minus trailing punctuation. Anything else (unsafe
    schemes, words that are not in the text) stays plain text."""
    spans: list[tuple[int, int, str]] = []

    def free(a: int, b: int) -> bool:
        return all(b <= s0 or a >= e0 for s0, e0, _ in spans)

    for lk in sorted(links or [], key=lambda lk: -len(lk.get("text", ""))):
        words, href = lk.get("text", ""), lk.get("href", "")
        if not words or not href.lower().startswith(("http://", "https://")):
            continue
        start = 0
        while (i := text.find(words, start)) >= 0:
            if free(i, i + len(words)):
                spans.append((i, i + len(words), href))
                break
            start = i + 1
    for m in _BARE_URL_RE.finditer(text):
        url = m.group(0).rstrip(_URL_TRAILING)
        # A ")" that closes a "(" inside the URL belongs to it (Wikipedia).
        if m.group(0)[len(url):].startswith(")") and url.count("(") > url.count(")"):
            url += ")"
        a, b = m.start(), m.start() + len(url)
        if len(url) > len("https://") and free(a, b):
            spans.append((a, b, url))
    out, pos = [], 0
    for a, b, href in sorted(spans):
        out.append(_html_escape(text[pos:a]))
        out.append(f'<a href="{_attr(href)}">{_html_escape(text[a:b])}</a>')
        pos = b
    out.append(_html_escape(text[pos:]))
    return "".join(out)


def _plain_shownotes(text: str) -> str:
    """Plain text as show-note paragraphs, one per non-blank line, with any
    URLs in it clickable."""
    return "".join(f"<p>{_linkify(ln)}</p>" for ln in text.split("\n") if ln.strip())


def _shownotes_header(label: str, link: str, byline: str = "") -> str:
    line = f"<p><strong>Source: {_html_escape(label)}</strong>"
    if byline:
        line += f"<br/>By {_html_escape(byline)}"
    if link:
        line += f' — <a href="{_attr(link)}">original</a>'
    return line + "</p>"


# Show-note budget per episode. Pocket Casts documents no limit; the real
# constraint is total feed size, and only the newest feedgen.FULL_NOTES_ITEMS carry full
# notes. Doubled from 24000 on 2026-11-10 (trial) so long, link-heavy posts are
# not cut off half way.
SHOW_NOTES_CHARS = 48000


def _interleaved_shownotes(label: str, segments: list[dict], link: str,
                           max_chars: int = SHOW_NOTES_CHARS, byline: str = "") -> str:
    """Full article as HTML with text, quotes and images in reading order, so
    the listener can scroll along. Image descriptions become captions."""
    parts = [_shownotes_header(label, link, byline)]
    used = len(parts[0])
    for seg in segments:
        if seg["type"] in ("text", "dialogue") and is_cruft_line(seg["text"]):
            continue
        if seg["type"] != "image":
            body = _linkify(seg["text"], seg.get("links"))
        if seg["type"] == "text":
            part = f"<p>{body}</p>"
        elif seg["type"] == "question":
            part = f"<p><strong>Q: {body}</strong></p>"
        elif seg["type"] == "dialogue":
            part = (f"<p><strong>{_html_escape(seg['speaker'])}:</strong> "
                    f"{body}</p>")
        elif seg["type"] == "heading":
            part = f"<h3>{body}</h3>"
        elif seg["type"] == "quote":
            part = f"<blockquote>{body}</blockquote>"
        elif seg["type"] == "footnote":
            part = f"<p><small><em>Footnote: {body}</em></small></p>"
        elif seg["type"] == "image":
            cap = seg.get("caption") or seg.get("description") or ""
            figcap = f"<figcaption>{_html_escape(cap)}</figcaption>" if cap else ""
            part = (f'<figure><img src="{_attr(seg["src"])}" '
                    f'loading="lazy"/>{figcap}</figure>')
        else:
            continue
        # Budget the RENDERED part, not the raw text: images were previously
        # free (a <figure> with a long CDN URL cost nothing), and escaping
        # turns one "&" into five characters. 92 of 711 episodes hit the
        # downstream slice (then 25000 chars); two of them were cut mid-tag.
        if used + len(part) + 1 > max_chars:
            parts.append("<p>…</p>")
            break
        parts.append(part)
        used += len(part) + 1  # +1 for the newline "\n".join adds
    return "\n".join(parts)


def _safe_truncate_html(html_: str, limit: int) -> str:
    """Cut assembled show-note HTML without splitting a tag.

    A blind slice landed inside "</figcaption>" (ep. 573) and "</strong>"
    (ep. 605), and feedgen wraps the result in CDATA verbatim."""
    if len(html_) <= limit:
        return html_
    cut = html_[:limit]
    if cut.rfind("<") > cut.rfind(">"):   # a tag was left half-written
        cut = cut[:cut.rfind("<")]
    return cut.rstrip() + "\n<p>…</p>"


def _spoken_byline(bylines: list[str] | None, source_name: str, language: str) -> str:
    """The post's authors as one spoken phrase, or "" when there is nothing
    worth saying: no byline, or one that only repeats the source's name."""
    names = [n for n in bylines or [] if n.casefold() != source_name.casefold()]
    if not names:
        return ""
    joiner = " og " if language == "da" else " and "
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + joiner + names[-1]


def _episode_intro(title: str, source_name: str, language: str,
                   preview: bool = False, fetch_issue: bool = False,
                   bylines: list[str] | None = None) -> str:
    # fetch_issue: a subscriber cookie was configured but the full body still
    # didn't come back (expired session, etc.) — say "problem", not "paywall",
    # so Hans hears that something needs fixing (ep. 243 feedback).
    date_str = spoken_date(utcnow(), language)
    by = _spoken_byline(bylines, source_name, language)
    if language == "da":
        base = (f"{title}. Af {by}, fra {source_name}, {date_str}." if by
                else f"{title}. Fra {source_name}, {date_str}.")
        if preview and fetch_issue:
            base += (" Bemærk: der var et problem med at hente den fulde version"
                     " af dette betalte indlæg — dette er kun det gratis uddrag.")
        elif preview:
            base += " Bemærk: dette er kun et gratis uddrag af et betalt indlæg."
        return base
    base = (f"{title}. By {by}, from {source_name}, {date_str}." if by
            else f"{title}. From {source_name}, {date_str}.")
    if preview and fetch_issue:
        base += (" Note: there was a problem getting the full version of this"
                 " paid post — this is only the free excerpt.")
    elif preview:
        base += " Note: this is only the free preview of a paid post."
    return base


def _preview_outro(language: str, fetch_issue: bool = False) -> str:
    if fetch_issue:
        return ("Det var uddraget. Den fulde version kunne ikke hentes denne gang — "
                "abonnement-sessionen skal muligvis fornys. Linket findes i shownotes."
                if language == "da"
                else "That was the free excerpt. The full version could not be fetched "
                     "this time — the subscription session may need renewing. The link "
                     "is in the show notes.")
    return ("Det var uddraget. Resten af dette indlæg kræver et betalt abonnement; "
            "linket findes i shownotes." if language == "da"
            else "That was the free preview. The rest of this post requires a paid "
                 "subscription; the link is in the show notes.")


def _episode_outro(language: str, has_images: bool) -> str:
    if language == "da":
        return ("Det var alt for denne artikel. Links og billeder findes i shownotes."
                if has_images else "Det var alt. Linket findes i shownotes.")
    return ("That's it for this article. Links and images are in the show notes."
            if has_images else "That's it. The original link is in the show notes.")


def _source_cover(source: SourceDef) -> bytes | None:
    from .covers import cover_path

    try:
        return cover_path(source.slug, source.name).read_bytes()
    except Exception:
        return None


def _image_marker(description: str, n: int, language: str) -> str:
    """The app's own line about an image. The article's caption is NOT folded in
    here any more — it gets its own spoken block in the narrator's voice, so
    borrowing it as a fallback would read it twice."""
    detail = description
    if language == "da":
        return f"Her er et billede. {detail}" if detail else \
            f"Artiklen har et billede her, nummer {n}. Se episodens shownotes."
    return f"There is an image here. {detail}" if detail else \
        f"The article includes an image here, number {n}. See the show notes."


def _conversation_blocks(analysis: dict, main_voice: str, language: str,
                         speaker_voice) -> list[dict]:
    """Narrate a screenshotted thread/chat: announcer intro per message in the
    main voice, message text in the (persistent) speaker voice."""
    intro = ("Her er et skærmbillede af en samtale. " if language == "da"
             else "There is a screenshot of a conversation here. ")
    desc = analysis.get("description", "")
    blocks = [{"voice": main_voice, "text": f"{intro}{desc}", "chapter": None}]
    for msg in analysis.get("messages", [])[:10]:
        speaker = str(msg.get("speaker", "")).strip() or ("Ukendt" if language == "da" else "Unknown")
        text = str(msg.get("text", "")).strip()[:600]
        if not text:
            continue
        says = f"{speaker} skriver:" if language == "da" else f"{speaker} writes:"
        blocks.append({"voice": main_voice, "text": says, "chapter": None})
        blocks.append({"voice": speaker_voice(speaker), "text": text, "chapter": None})
    return blocks


def _build_blocks(title: str, intro: str, segments: list[dict], main_voice: str,
                  quote_voice: str, describer_voice: str, language: str,
                  max_chars: int | None,
                  images_meta: dict[str, dict], speaker_voice,
                  source_label: str = "", question_voice: str = "") -> tuple[list[dict], list[dict]]:
    """Turn ordered segments into TTS blocks (voice switches for quotes and
    screenshot conversations, chapter marks at images). Returns (blocks, images_used)."""
    blocks: list[dict] = [{
        "voice": main_voice, "text": intro,
        "chapter": {"title": title, "image": None},
    }]
    images: list[dict] = []
    pending: list[str] = []
    used = len(title)

    def flush() -> None:
        nonlocal pending
        if pending:
            blocks.append({"voice": main_voice, "text": "\n".join(pending), "chapter": None})
            pending = []

    for seg in segments:
        if max_chars is not None and used >= max_chars:
            break
        if seg["type"] in ("text", "dialogue") and is_cruft_line(seg["text"]):
            continue
        if seg["type"] == "text":
            pending.append(scrub_light(seg["text"]))
            used += len(seg["text"])
        elif seg["type"] == "dialogue":
            # A transcribed interview turn: read in the speaker's own voice.
            # The article's author/source keeps the main voice.
            flush()
            spk = seg["speaker"]
            is_source = source_label and spk.lower() in source_label.lower()
            voice = main_voice if is_source else speaker_voice(spk)
            blocks.append({"voice": voice, "text": scrub_light(seg["text"]),
                           "chapter": None})
            used += len(seg["text"])
        elif seg["type"] == "heading":
            # A section heading starts a chapter and is spoken as a lead-in.
            flush()
            head = scrub_light(seg["text"])[:120]
            blocks.append({
                "voice": main_voice, "text": head,
                "chapter": {"title": head[:80], "image": None},
            })
            used += len(seg["text"])
        elif seg["type"] == "question":
            # A reader-mailbag question: distinct voice + spoken cue so it's clearly
            # a question, not part of the author's answer. The answer follows as
            # normal text in the main voice.
            flush()
            q = scrub_light(seg["text"])
            cue = "En læser spørger: " if language == "da" else "A reader asks: "
            blocks.append({
                "voice": question_voice or quote_voice,
                "text": f"{cue}{q}",
                "chapter": {"title": q[:70], "image": None},
            })
            used += len(seg["text"])
        elif seg["type"] == "quote":
            flush()
            blocks.append({"voice": quote_voice, "text": scrub_light(seg["text"]), "chapter": None})
            used += len(seg["text"])
        elif seg["type"] == "footnote":
            # Announced and read in the quote voice so it's audibly an aside
            # rather than part of the sentence it hangs off (ep 310 feedback:
            # "with an announcement like 'footnote: …' where the footnote is
            # emphasized"). No chapter mark — an aside shouldn't fragment the
            # chapter list.
            flush()
            note = scrub_light(seg["text"])
            cue = "Fodnote: " if language == "da" else "Footnote: "
            blocks.append({"voice": quote_voice, "text": f"{cue}{note}",
                           "chapter": None})
            used += len(seg["text"])
        elif seg["type"] == "image" and len(images) < 8:
            flush()
            n = len(images) + 1
            caption = seg["caption"][:200]
            meta = images_meta.get(seg["src"], {})
            analysis = meta.get("analysis") or {}
            seg["description"] = analysis.get("description", "")
            images.append(seg)
            chapter = {
                "title": caption or seg["description"][:80] or f"Image {n}",
                "image": meta.get("jpeg"),
            }
            if analysis.get("kind") == "conversation":
                convo = _conversation_blocks(analysis, main_voice, language, speaker_voice)
                convo[0]["chapter"] = chapter
                blocks.extend(convo)
                used += sum(len(b["text"]) for b in convo)
            elif analysis.get("kind") == "text" and analysis.get("text"):
                # A text screenshot: read its actual words, not just a description.
                # scrub_light linearizes any markdown/pipe table into spoken prose so
                # the TTS voice never reads "|" and "---" aloud (ep. 232 feedback).
                raw_shot = analysis["text"].strip()
                is_table = has_markdown_table(raw_shot)
                shot_text = scrub_light(raw_shot)[:2000]
                if language == "da":
                    marker = "Her er en tabel. " if is_table else "Her er et skærmbillede med tekst. "
                else:
                    marker = "There is a table here. " if is_table else "There is a text screenshot here. "
                seg["description"] = shot_text  # show notes carry the (cleaned) text too
                blocks.append({
                    "voice": describer_voice,
                    "text": f"{marker}{shot_text}",
                    "chapter": chapter,
                })
                used += len(shot_text)
            else:
                blocks.append({
                    "voice": describer_voice,
                    "text": _image_marker(seg["description"], n, language),
                    "chapter": chapter,
                })
                used += len(seg["description"])
            # The article's own caption, read in the article's own voice. The
            # describer is the app talking; the caption is the publication
            # talking, so it does not belong to the describer (voices.py:154).
            if caption:
                spoken = scrub_light(caption)
                cue = "Billedtekst: " if language == "da" else "Caption: "
                blocks.append({"voice": main_voice, "text": f"{cue}{spoken}",
                               "chapter": None})
                used += len(spoken)
    flush()
    return blocks, images


def _paywall_action(fetch_issue: bool, body_chars: int) -> str:
    """What to do with a paywalled post: 'defer' (requeue as pending) when a
    subscriber cookie exists but access failed — no previews from sources Hans
    pays for; otherwise 'preview' a substantial free excerpt or 'skip' a stub."""
    if fetch_issue:
        return "defer"
    return "preview" if body_chars >= 600 else "skip"


async def process_episode(ep_id: int, source: SourceDef) -> None:
    with db.session() as s:
        ep = s.get(Episode, ep_id)
        if not ep or ep.status not in ("pending", "error"):
            return
        ep.status = "processing"
        ep.error = ""
        s.add(ep)
        s.commit()
        title, link, description = ep.title, ep.link, ep.description
        source_text = ep.source_text
        course = course_meta(ep.provenance)
    note_started(ep_id)

    def _keep_course(prov_: dict) -> dict:
        # Skip exits rewrite provenance; the course key must survive them or
        # a later redo narrates the part as a plain article.
        return {**prov_, "course": course} if course else prov_

    try:
        is_pdf = bool(link) and urlparse(link).path.lower().endswith(".pdf")
        # PDFs from feeds (e.g. a research-proof link) don't narrate into a
        # useful episode — only queue-approved items (allow_pdf) take the
        # extraction path.
        if is_pdf and not source.allow_pdf:
            log.info("skipping PDF link (not narratable): %s", link)
            with db.session() as s:
                ep = s.get(Episode, ep_id)
                ep.status = "skipped"
                ep.error = "PDF source — not narratable"
                ep.provenance = json.dumps(_keep_course({
                    "pipeline_version": PIPELINE_VERSION, "skipped": "pdf", "link": link,
                }))
                s.add(ep)
                s.commit()
            return

        body, segments, og_image = "", [], ""
        html_text = ""
        paywalled = False
        fetch_issue = False
        bylines: list[str] = []  # the post's own authors, when the source says
        dr_liveblog = False
        followed_link = ""  # set below if a social post's outbound link was followed
        link_source = ""    # the social post `followed_link` came from
        link_follow = ""    # outcome string for provenance, set only for link-forwarding posts
        if is_pdf:
            # A shared PDF has no page title, so the episode stayed "Untitled"
            # and the narration opened by saying so (ep. 403).
            pdf_name, body = await fetch_pdf(link)
            if pdf_name and (not title or title == "Untitled"):
                title = pdf_name
            sref = None
        else:
            sref = substack_ref(source, link) if link else None
        if sref:
            # Substack: use the post API (cookie-safe, definitive audience).
            post = await fetch_post(*sref)
            if post:
                bylines = post.get("bylines") or []
            full = bool(post) and is_full_post(post, source.paid)
            if full and post["body_html"]:
                html_text = post["body_html"]
                # Substack body_html is clean article HTML — a direct DOM parse
                # keeps images and section headings that trafilatura drops here.
                _, segments = segments_from_clean_html(html_text)
                _, body = extract_article(html_text, link)
                og_image = post["cover_image"]
                title = post["title"] or title
            elif post and not full:
                paywalled = True
                # Only sources Hans actually pays for (paid: true in sources.yaml)
                # get the defer/surface treatment. A configured cookie alone is
                # NOT entitlement: the substack.com cookie exists for every
                # publication, including ones with only a free signup, and their
                # paid posts are legitimately preview-only (2026-07-23 lesson).
                fetch_issue = source.paid
                # Keep the preview content (Substack returns the free excerpt as
                # body_html) so a substantial preview can still become an episode.
                if post["body_html"]:
                    html_text = post["body_html"]
                    _, segments = segments_from_clean_html(html_text)
                    _, body = extract_article(html_text, link)
                    og_image = post["cover_image"]
                    title = post["title"] or title
                log.warning(
                    "PAYWALL (substack %s, audience=%s, delivered %d/%d words%s) for %s",
                    sref[0], post["audience"], post["delivered_words"],
                    post["wordcount"],
                    " DESPITE subscriber cookie — session may be expired"
                    if fetch_issue else "", link)
            # post is None -> fall through to the generic HTML fetch below
        if not is_pdf and (not sref or (not html_text and not paywalled)):
            if link:
                fetch_url = _substack_fetch_url(source, link)
                try:
                    html_text = await fetch_html(fetch_url)
                    extracted_title, segments = extract_segments(html_text, fetch_url)
                    _, body = extract_article(html_text, fetch_url)
                    og_image = extract_og_image(html_text, fetch_url)
                    # DR liveblogs hide every update behind a live-centre
                    # iframe, so the generic pass above sees only the teaser
                    # and page furniture. Rebuild the real posts from the
                    # page's own JSON when they're there.
                    liveblog = dr_liveblog_html(html_text)
                    if liveblog:
                        _, segments = segments_from_clean_html(liveblog)
                        _, body = extract_article(liveblog, fetch_url)
                        dr_liveblog = True
                    if not title or title == "Untitled":
                        title = extracted_title or title
                    # Link-forwarding social post (X/Bluesky/Mastodon/Threads):
                    # the post is a pointer, not the payload — follow it to the
                    # article it links to (ep. 253 feedback). Keep the post's
                    # own extraction above as the fallback for every skip path
                    # below — that fallback is today's floor, never a hard
                    # error. `link_follow` records which path was taken, for
                    # provenance, even when nothing was followed.
                    if is_link_forwarding_post(fetch_url):
                        target = outbound_link(html_text, fetch_url)
                        if not target:
                            link_follow = "skipped: no outbound link found"
                        else:
                            if is_short_link(target):
                                # Resolve BEFORE the same-platform check: a
                                # t.co link on X typically resolves right back
                                # to an x.com-native article (ep. 253
                                # live-test), and catching that here avoids a
                                # pointless fetch of a page we'd reject anyway.
                                target = await resolve_short_link(target)
                            if is_link_forwarding_post(target):
                                link_follow = "skipped: same-platform article"
                            else:
                                target_bylines: list[str] = []
                                try:
                                    # A link into Substack goes through the
                                    # post API, not the generic fetch: that is
                                    # the only cookie-aware path, so a paid
                                    # essay pointed at by a tweet arrives in
                                    # full instead of as its free preview.
                                    tref = substack_ref_from_url(target)
                                    tpost = await fetch_post(*tref) if tref else None
                                    if tpost and tpost["accessible"] and tpost["body_html"]:
                                        target_html = tpost["body_html"]
                                        _, target_segs = segments_from_clean_html(target_html)
                                        _, target_body = extract_article(target_html, target)
                                        target_title = tpost["title"]
                                        target_image = tpost["cover_image"]
                                        target_bylines = tpost.get("bylines") or []
                                    else:
                                        target_html = await fetch_html(target)
                                        target_title, target_segs = extract_segments(target_html, target)
                                        _, target_body = extract_article(target_html, target)
                                        target_image = extract_og_image(target_html, target)
                                except Exception as exc:
                                    log.warning("outbound link fetch failed for %s -> %s: %s",
                                                fetch_url, target, exc)
                                    link_follow = "skipped: fetch failed"
                                else:
                                    if looks_like_boilerplate(target_body):
                                        link_follow = "skipped: js-shell"
                                    elif len(target_body) <= len(body):
                                        # Must be a real improvement over what
                                        # we already have — a shorter-or-equal
                                        # target never replaces the post's own
                                        # extraction (ep. 253 live-test: a
                                        # JS-shell page can clear a bare
                                        # length floor but not this one).
                                        link_follow = "skipped: not longer than post"
                                    else:
                                        html_text, segments, body = target_html, target_segs, target_body
                                        og_image = target_image or og_image
                                        title = target_title or title
                                        bylines = target_bylines
                                        link_source, link = fetch_url, target
                                        followed_link = target
                                        link_follow = "followed"
                except Exception as exc:
                    log.warning("fetch/extract failed for %s: %s", fetch_url, exc)
            paywalled = bool(link) and is_paywalled(body, html_text)

        # Paywalled: a substantial free preview still becomes an episode, clearly
        # bracketed as a preview (start + end). Only a thin stub is skipped.
        # Fetch-issue (subscriber cookie present but access denied): DEFER — back
        # to pending so every poll retries it and the episode is generated in
        # full once the session cookie is refreshed. No preview is published.
        is_preview = False
        action = _paywall_action(fetch_issue, len(body)) if paywalled else "full"
        if action == "defer":
            log.warning("DEFER %s — paid post, subscriber session broken; "
                        "will retry on next poll", link)
            with db.session() as s:
                ep = s.get(Episode, ep_id)
                ep.status = "pending"
                ep.error = ("paid post deferred — subscriber session expired; "
                            "retries every poll until the cookie is refreshed")
                s.add(ep)
                s.commit()
            return
        if action == "preview":
            is_preview = True
        elif action == "skip":
            with db.session() as s:
                ep = s.get(Episode, ep_id)
                ep.status = "skipped"
                ep.error = "paywalled — preview too short to narrate"
                ep.provenance = json.dumps(_keep_course({
                    "pipeline_version": PIPELINE_VERSION, "skipped": "paywall",
                    "link": link, "body_chars": len(body),
                }))
                s.add(ep)
                s.commit()
            return
        if course and not link:
            # A course script is the finished spoken text: nothing to fetch,
            # and the strip_html fallback below would eat "Vec<T>" or "a < b".
            body = source_text
        if len(body) < 200:
            # Page unfetchable/paywalled: best remaining source is the feed
            # entry itself. NEVER the description — a previous bad run may have
            # overwritten it with generated show notes (episode 32 incident).
            from .summarize import looks_meta

            # Both fields can hold HTML (feed entries carry markup; show notes
            # are built as HTML), and this fallback fed it straight to the TTS
            # — eps 330/332 narrated "<p><strong>Source: Inbox</strong></p>"
            # aloud, tags and all (2026-07-31).
            candidates = [t for t in (strip_html(source_text), strip_html(description))
                          if len(t) > len(body) and not looks_meta(t)]
            if candidates:
                body = max(candidates, key=len)
        if len(body) < 40:
            # Fetch succeeded but there's no article text — a discussion/open
            # thread or a link-only post. Skip cleanly (not a retryable error).
            if html_text or source_text or description:
                log.info("no article content for %s — skipping (thread/link post)", link)
                with db.session() as s:
                    ep = s.get(Episode, ep_id)
                    ep.status = "skipped"
                    ep.error = "no article content (discussion/thread or link-only post)"
                    ep.provenance = json.dumps(_keep_course({
                        "pipeline_version": PIPELINE_VERSION, "skipped": "no-content",
                        "link": link,
                    }))
                    s.add(ep)
                    s.commit()
                return
            raise RuntimeError("could not extract meaningful article text")

        # max_chars is opt-in per source now; by default the whole article is
        # narrated. When a source does set it the cut still happens, but it is
        # recorded rather than silent — ep 239 lost 66% of a 117k-char review
        # and the only signal was Hans noticing "it is missing a bunch of
        # stuff" two weeks later.
        dropped_chars = max(0, len(body) - source.max_chars) if source.max_chars else 0
        if dropped_chars:
            log.warning("TRUNCATED %s: narrating %d of %d chars (dropped %d, %.0f%%) "
                        "— max_chars=%d for source %s", title[:50], source.max_chars,
                        len(body), dropped_chars,
                        100 * dropped_chars / len(body), source.max_chars, source.slug)
            body = body[: source.max_chars]
        language = course["language"] if course else detect_language(f"{title}\n{body}")
        # Voice roster key: the source is the "blogger" for rss feeds; for the
        # inbox each site/domain is its own blogger and keeps its own voice.
        roster_key = source.slug
        if source.type == "inbox" and link:
            roster_key = urlparse(link).netloc.removeprefix("www.")
        voice = pick_voice(source, language, roster_key)
        # Kept so a mid-episode ElevenLabs failure falls back to this source's
        # own edge-tts voice rather than a US-English default reading Danish.
        edge_voice = voice
        # ElevenLabs main voice: only if the source is toggled on AND the whole
        # episode fits the remaining monthly budget (else stay on edge-tts).
        from . import elevenlabs
        if elevenlabs.el_enabled(source.slug):
            est = len(body) + 600  # body + intro/outro/markers
            remaining = await elevenlabs.budget_remaining()
            if elevenlabs.configured() and est <= remaining:
                voice = f"eleven:{source.el_voice or elevenlabs.DEFAULT_VOICE}"
                log.info("elevenlabs voice for [%s] (~%d chars, %d remaining)",
                         source.slug, est, remaining)
            else:
                log.info("elevenlabs enabled for [%s] but budget short (need ~%d, have %d) — edge-tts",
                         source.slug, est, remaining)

        # Interview transcripts (speaker labels at paragraph start) become
        # per-speaker dialogue segments so each voice is read differently.
        segments = mark_dialogue(segments)
        # Unlabelled reader mailbags: tag question paragraphs so they're read in a
        # distinct voice with a spoken cue, making Q vs A clear (ep. 232 feedback).
        segments = mark_qa(segments)
        seg_chars = sum(len(s_.get("text", "")) for s_ in segments)
        images: list[dict] = []
        source_label = _source_label(source, link)
        # A redo re-reads ep.title, which already carries the source label (and
        # possibly a [Preview] marker) from the previous render. Strip them
        # before they are re-applied below, or each regeneration stacks another
        # copy — ep. 403 came back as "grc.com: grc.com: Untitled". RSS sources
        # hid this because their title is refreshed from the feed every time.
        title = title.removeprefix("[Preview] ").removeprefix(f"{source_label}: ")
        if course:
            title = episode_title(course)
        # The same names the intro speaks, for the show-notes header ("" when
        # there is no byline or it only repeats the source's name).
        by_line = "" if course else _spoken_byline(bylines, source.name, "en")
        intro = course_intro(course) if course else _episode_intro(
            title, source.name, language, preview=is_preview, fetch_issue=fetch_issue,
            bylines=bylines)

        # Outro: previews get an explicit "that was the free preview" sign-off.
        def outro(has_images: bool) -> str:
            if course:
                return course_outro(course)
            return (_preview_outro(language, fetch_issue=fetch_issue)
                    if is_preview else _episode_outro(language, has_images))
        cover = _source_cover(source)
        episode_image = og_image
        if episode_image:
            art = await fetch_image_jpeg(episode_image, max_px=1400)
            cover = art or cover
        prov: dict = {
            "pipeline_version": PIPELINE_VERSION, "source": source.slug,
            "link": link, "language": language,
            "generated_at": utcnow().isoformat(),
        }
        if course:
            prov["course"] = course
        if bylines:
            prov["bylines"] = bylines
        if dropped_chars:
            # How much of the article never made it into the audio, so a
            # silently-shortened episode is visible in the admin UI and to any
            # monitoring that reads provenance (ep 239).
            prov["truncated_chars"] = dropped_chars
            prov["body_chars"] = source.max_chars
        if dr_liveblog:
            # Distinguishes a genuinely brief liveblog from one that lost its
            # updates to the iframe again, for the shortness monitor.
            prov["dr_liveblog"] = True
        if link_follow:
            # Set for every link-forwarding post (X/Bluesky/Mastodon/Threads),
            # whether or not a link was actually followed, so the admin UI
            # shows why (e.g. "skipped: same-platform article").
            prov["link_follow"] = link_follow
        if followed_link:
            # `link` above is already the followed article; keep the original
            # social post visible too, so the admin UI shows what happened.
            prov["followed_link"] = followed_link
            prov["link_source"] = link_source
        spoken_blocks: list[dict] = []

        if source.narrate_mode == "summary" and len(body) < 400:
            # Too little content to summarize without hallucination: read the
            # source text verbatim and point at the show notes.
            script = f"{intro}\n\n{scrub_light(body)}\n\n{outro(False)}"
            show_notes = _shownotes_header(source_label, link, by_line) + \
                f"<p>{_linkify(body[:800])}</p>"
            spoken_blocks = [{"voice": voice, "text": script}]
            prov.update({"path": "verbatim-short", "voices": {"main": voice},
                         "generator": "extract", "scrub": "light",
                         "note": f"body only {len(body)} chars; LLM summary skipped"})
            async with _tts_lock:
                filename, size, seconds = await synthesize(
                    script, voice=voice, title=title, album=source.name,
                    artist=source.name, date=str(utcnow().year), cover=cover,
                )
        elif source.narrate_mode == "summary":
            script, notes, gen_prov = await article_summary(title, body, language, link)
            script = f"{intro}\n\n{script}\n\n{outro(False)}"
            show_notes = _shownotes_header(source_label, link, by_line) + \
                _plain_shownotes(notes)
            spoken_blocks = [{"voice": voice, "text": script}]
            prov.update({"path": "summary", "voices": {"main": voice}, **gen_prov})
            async with _tts_lock:
                filename, size, seconds = await synthesize(
                    script, voice=voice, title=title, album=source.name,
                    artist=source.name, date=str(utcnow().year), cover=cover,
                )
        elif segments and seg_chars >= 200:
            # Structured narration: quotes in a second voice, images described
            # (screenshot conversations acted out per speaker) and embedded as
            # chapter art.
            quote_voice = pick_voice(
                SourceDef(**{**source.__dict__, "voice": ""}),
                language, f"{roster_key}#quotes",
            )
            aliases = load_config().speaker_aliases

            def speaker_key(name: str) -> str:
                return aliases.get(name.lower().lstrip("@")) or \
                    f"speaker:{name.lower().lstrip('@').replace(' ', '-')[:40]}"

            def speaker_voice(name: str) -> str:
                return assign_voice(speaker_key(name), language)

            image_srcs = [s_["src"] for s_ in segments if s_["type"] == "image"][:8]
            jpeg_list = await asyncio.gather(*(fetch_image_jpeg(u) for u in image_srcs))
            images_meta: dict[str, dict] = {}
            for src, jpeg in zip(image_srcs, jpeg_list, strict=True):
                analysis = await vision_analyze(jpeg, language) if jpeg else None
                images_meta[src] = {"jpeg": jpeg, "analysis": analysis}
            # Drop undownloadable/tiny images (avatars, icons) from narration.
            segments = [
                s_ for s_ in segments
                if s_["type"] != "image" or images_meta.get(s_["src"], {}).get("jpeg")
            ]

            # Resolve every named speaker BEFORE narration: who they are needs
            # an LLM call, and the block builder below is synchronous. Each
            # lookup is cached forever, so this costs one call per speaker the
            # roster has never seen. Skipping it just falls back to the pool.
            named: dict[str, str] = {
                speaker_key(s_["speaker"]): s_["speaker"]
                for s_ in segments
                if s_.get("type") == "dialogue" and s_.get("speaker")
            }
            for meta_ in images_meta.values():
                convo = meta_.get("analysis") or {}
                if convo.get("kind") == "conversation":
                    for msg in convo.get("messages", [])[:10]:
                        who = str(msg.get("speaker", "")).strip()
                        if who:
                            named[speaker_key(who)] = who
            if named:
                await warm_speaker_voices(
                    named, language, frozenset({voice, quote_voice}),
                    context=f"from {source.name}, titled {title!r}")

            # One describer across every source — it is the app's own voice
            # rather than the publication's, so it should not change identity
            # between feeds (Hans, 2026-08-08).
            image_voice = describer_voice(language)
            # Distinct voice for reader-mailbag questions (only used if mark_qa fired).
            question_voice = pick_voice(
                SourceDef(**{**source.__dict__, "voice": ""}),
                language, f"{roster_key}#questions",
            )
            blocks, images = _build_blocks(
                title, intro, segments, voice, quote_voice, image_voice,
                language, source.max_chars, images_meta, speaker_voice,
                source_label=source_label, question_voice=question_voice,
            )
            if source.danish_perspective:
                try:
                    from .summarize import danish_perspective

                    with db.session() as s:
                        recent = recent_dk_claims(s, exclude_id=ep_id)
                    dk_text, dk_prov = await danish_perspective(
                        title, body, language, recent_claims=recent)
                    dk_voice = assign_voice(f"danish-perspective:{language}", language)
                    blocks.append({
                        "voice": dk_voice, "text": dk_text,
                        "chapter": {"title": "Set fra Danmark" if language == "da"
                                    else "The view from Denmark", "image": None},
                    })
                    prov.update(dk_prov)
                    prov["voices_dk"] = dk_voice
                except Exception as exc:
                    log.warning("danish perspective skipped for %s: %s", title[:40], exc)
                    prov["dk_error"] = str(exc)[:200]
            blocks.append({
                "voice": voice, "text": outro(bool(images)),
                "chapter": None,
            })
            spoken_blocks = [
                {"voice": b["voice"], "text": b["text"],
                 **({"chapter": b["chapter"]["title"]} if b.get("chapter") else {})}
                for b in blocks
            ]
            prov.update({
                "path": "structured",
                "voices": {"main": voice, "quote": quote_voice,
                           "images": image_voice},
                "images": len(images),
                "conversations": sum(
                    1 for m in images_meta.values()
                    if (m.get("analysis") or {}).get("kind") == "conversation"
                ),
                "generator": "extract+vision", "scrub": "light",
            })
            qa_n = sum(1 for s_ in segments if s_.get("type") == "question")
            if qa_n:
                prov["qa_questions"] = qa_n
                prov["voices"]["question"] = question_voice

            # Episode artwork: the page's lead image (og/cover, fetched above),
            # else the MOST PROMINENT body image — the largest by pixel area,
            # re-fetched at cover resolution.
            if not episode_image and images:
                prominent = max(
                    (im["src"] for im in images),
                    key=lambda s_: image_area(images_meta.get(s_, {}).get("jpeg") or b""),
                    default="",
                )
                if prominent:
                    episode_image = prominent
                    art = await fetch_image_jpeg(prominent, max_px=1400)
                    cover = art or images_meta.get(prominent, {}).get("jpeg") or cover

            async with _tts_lock:
                filename, size, seconds = await synthesize_blocks(
                    blocks, title=title, album=source.name,
                    artist=source.name, date=str(utcnow().year), cover=cover,
                    fallback_voice=edge_voice,
                )
            show_notes = _interleaved_shownotes(source_label, segments, link, byline=by_line)
        else:
            # A verbatim course part is the author's own text: scrub_light
            # would turn "C#" into "C" and "__init__" into "init".
            spoken = body if course and course.get("verbatim") else scrub_light(body)
            script = f"{intro}\n\n{spoken}\n\n{outro(False)}"
            show_notes = _shownotes_header(source_label, link, by_line) + \
                _plain_shownotes(body)
            spoken_blocks = [{"voice": voice, "text": script}]
            prov.update({"path": "plain", "voices": {"main": voice},
                         "generator": "extract", "scrub": "light"})
            async with _tts_lock:
                filename, size, seconds = await synthesize(
                    script, voice=voice, title=title, album=source.name,
                    artist=source.name, date=str(utcnow().year), cover=cover,
                )

        if course and not link:
            # Notes, then the full transcript: the listener can read along or
            # look something up later. A script part has no images to add.
            show_notes = (course_show_notes(course) + "\n<h3>Transcript</h3>\n"
                          + _plain_shownotes(body))
        elif course:
            # Course header and notes first, so the length cap can only ever
            # trim the chapter's text and images below them.
            show_notes = course_show_notes(course) + "\n" + show_notes
        if is_preview:
            prov["preview"] = True
            if fetch_issue:
                prov["fetch_issue"] = True
                banner = ("<p><strong>⚠ Fetch problem — a subscriber cookie is "
                          "configured but only the free excerpt came back; the "
                          "substack.com session may have expired.</strong></p>")
            else:
                banner = ("<p><strong>⚠ Preview only — this is the free excerpt of a "
                          "paid post; the full article requires a subscription.</strong></p>")
            show_notes = banner + show_notes
        with db.session() as s:
            ep = s.get(Episode, ep_id)
            # Feed title makes the source explicit (esp. in the combined feed) and
            # flags a preview up front.
            if course:
                ep.title = title  # already episode_title(course); no source label
            else:
                base_title = f"{source_label}: {title}" if source.type != "digest" else title
                ep.title = f"[Preview] {base_title}" if is_preview else base_title
            ep.audio_file = filename
            ep.audio_bytes = size
            ep.audio_seconds = seconds
            ep.voice = voice
            ep.status = "ready"
            # A course part keeps the slot create_course gave it, so a redo
            # or a slow chapter never jumps the series order.
            if not (course and ep.published_at):
                ep.published_at = utcnow()
            # Belt and braces: _interleaved_shownotes already budgets on the
            # rendered length, so this only ever fires on an unforeseen shape.
            ep.description = _safe_truncate_html(show_notes, SHOW_NOTES_CHARS + 1000)
            ep.image_url = episode_image
            ep.script = json.dumps({"blocks": spoken_blocks}, ensure_ascii=False)
            ep.provenance = json.dumps(prov, ensure_ascii=False)
            s.add(ep)
            s.commit()
        log.info("episode ready: [%s] %s (%ss)", source.slug, title, seconds)
    except Exception as exc:
        log.exception("episode %s failed", ep_id)
        with db.session() as s:
            ep = s.get(Episode, ep_id)
            if ep is None:  # retention cleanup can drop the row mid-render
                return
            ep.status = "error"
            ep.error = str(exc)[:500]
            s.add(ep)
            s.commit()


async def _enrich_items(items: list[dict], min_summary: int = 120) -> None:
    """Feeds like DR's carry only headlines — fetch the article lead for those."""
    semaphore = asyncio.Semaphore(4)

    async def enrich(item: dict) -> None:
        if len(strip_html(item.get("summary", ""))) >= min_summary or not item.get("link"):
            return
        async with semaphore:
            try:
                html_text = await fetch_html(item["link"])
                _, body = extract_article(html_text, item["link"])
                if body:
                    lead = body[:900]
                    if "." in lead[200:]:
                        lead = lead[: lead.rindex(".") + 1]
                    item["summary"] = lead
            except Exception as exc:
                log.warning("digest enrich failed for %s: %s", item.get("link"), exc)

    await asyncio.gather(*(enrich(i) for i in items))


def recent_dk_claims(session, days: int = 7, limit: int = 60,
                     exclude_id: int | None = None) -> list[str]:
    """Sourced claims the Danish-perspective segment already made this week.

    Global across sources and rolling rather than calendar: the same Danmarks
    Statistik AI-adoption figure turned up in 14 of 45 days of episodes, twice
    on some days and across different blogs (eps. 793 and 800, hours apart).
    Newest first, so the cap drops the oldest claims rather than this morning's.

    `exclude_id` is the episode being (re)generated. A redo leaves the previous
    provenance in place until process_episode rewrites it at the end, so without
    this the new segment is forbidden from reusing its own figures.
    """
    cutoff = utcnow() - timedelta(days=days)
    query = select(Episode.provenance).where(Episode.created_at >= cutoff)
    if exclude_id is not None:
        query = query.where(Episode.id != exclude_id)
    # Ordered by the same column the window filters on; id only breaks ties.
    rows = session.exec(
        query.order_by(Episode.created_at.desc(), Episode.id.desc())
    ).all()
    claims: list[str] = []
    for prov in rows:
        if not prov or "dk_claims" not in prov:
            continue
        try:
            recorded = json.loads(prov).get("dk_claims") or []
        except ValueError:
            continue
        for claim in recorded:
            if isinstance(claim, str) and claim and claim not in claims:
                claims.append(claim)
    return claims[:limit]


def _digest_window(cutoff: datetime, now: datetime, language: str) -> str:
    """How long this edition actually covers, in words the script can reuse.

    The prompt used to say nothing, so the model filled the gap with "this
    week" on a digest that runs every morning (ep. 443 feedback)."""
    hours = max(1, round((now - cutoff).total_seconds() / 3600))
    if language == "da":
        if hours <= 36:
            return f"de seneste {hours} timer"
        return f"de seneste {round(hours / 24)} dage"
    if hours <= 36:
        return f"the last {hours} hours"
    return f"the last {round(hours / 24)} days"


async def build_digest(source: SourceDef) -> bool:
    """Build one digest episode from items newer than the last build,
    aggregated across all of the source's feed URLs."""
    urls = list(source.feed_urls())
    feeds = await asyncio.gather(
        *(_parse_feed(u) for u in urls), return_exceptions=True
    )

    with db.session() as s:
        last_iso = db.kv_get(s, f"digest_last:{source.slug}")
    cutoff = (
        datetime.fromisoformat(last_iso)
        if last_iso
        else utcnow() - timedelta(hours=24)
    )

    candidates = []
    for url, parsed in zip(urls, feeds, strict=True):
        if isinstance(parsed, Exception) or not getattr(parsed, "entries", None):
            log.warning("digest %s: feed failed [%s]: %s",
                        source.slug, url, _feed_error(parsed))
            continue
        for entry in parsed.entries:
            published = entry.get("published_parsed") or entry.get("updated_parsed")
            when = (
                datetime(*published[:6], tzinfo=UTC) if published else None
            )
            # No date -> can't tell if it's new; skip rather than re-include it in
            # every digest (all digest feeds carry dates in practice).
            if when is None or when <= cutoff:
                continue
            candidates.append(
                {"title": entry.get("title", ""), "summary": entry.get("summary", ""),
                 "link": entry.get("link", ""), "when": when}
            )

    # Dedupe (same story via several feeds) and keep the newest first.
    seen: set[str] = set()
    items = []
    for item in sorted(candidates, key=lambda i: i["when"], reverse=True):
        key = item["link"] or item["title"].lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
        if len(items) >= source.digest_max_items:
            break
    await _enrich_items(items)
    if not items:
        log.info("digest %s: nothing new since %s", source.slug, cutoff)
        return False

    now = utcnow()
    language = source.language if source.language in ("da", "en") else "da"
    date_str = spoken_date(now, language)
    script, gen_prov = await digest_script(
        source.name, date_str, items, language, window=_digest_window(cutoff, now, language))
    voice = pick_voice(source, language)
    title = f"{source.name} – {now.strftime('%Y-%m-%d %H:%M')}"

    async with _tts_lock:
        filename, size, seconds = await synthesize(
            script, voice=voice, title=title, album=source.name,
            artist=source.name, date=str(now.year), cover=_source_cover(source),
        )

    show_notes = "\n".join(
        f"• {i['title']}" + (f" — {i['link']}" if i["link"] else "") for i in items
    )
    prov = {
        "pipeline_version": PIPELINE_VERSION, "path": "digest",
        "source": source.slug, "language": language,
        "generated_at": now.isoformat(), "items": len(items),
        "voices": {"main": voice}, **gen_prov,
    }
    with db.session() as s:
        s.add(Episode(
            source_slug=source.slug,
            guid=f"digest:{source.slug}:{now.isoformat()}",
            title=title,
            description=show_notes[:2000],
            audio_file=filename, audio_bytes=size, audio_seconds=seconds,
            voice=voice, status="ready", published_at=now,
            script=json.dumps({"blocks": [{"voice": voice, "text": script}]},
                              ensure_ascii=False),
            provenance=json.dumps(prov, ensure_ascii=False),
        ))
        s.commit()
        db.kv_set(s, f"digest_last:{source.slug}", now.isoformat())
    log.info("digest ready: [%s] %d items, %ss", source.slug, len(items), seconds)
    return True


async def submit_url(url: str, title: str = "", language: str = "auto",
                     force: bool = False) -> int:
    """Create an inbox episode for a shared URL; processing happens async.

    force re-renders an episode that already exists — resharing a URL should
    stay a no-op, but a redo click is an explicit request to regenerate.
    """
    config = load_config()
    inbox = next(s for s in config.sources if s.type == "inbox")
    # Sharing a URL by hand is as deliberate as clicking generate on a queued
    # TickTick item, which already sets allow_pdf — the flag is there to stop
    # RSS feeds auto-narrating PDFs, not to block a deliberate share. Without
    # this a shared PDF is skipped outright (ep. 403, a Security Now transcript).
    overrides: dict = {"allow_pdf": True}
    if language in ("da", "en"):
        overrides |= {"language": language, "voice": ""}
    inbox = SourceDef(**{**inbox.__dict__, **overrides})
    with db.session() as s:
        existing = s.exec(
            select(Episode).where(
                Episode.source_slug == inbox.slug, Episode.guid == url
            )
        ).first()
        if existing:
            if force or existing.status == "error":  # retry by resubmitting
                existing.status = "pending"
                s.add(existing)
                s.commit()
                spawn(process_episode(existing.id, inbox))
            return existing.id
        ep = Episode(source_slug=inbox.slug, guid=url, title=title or "Untitled", link=url)
        s.add(ep)
        try:
            s.commit()
        except IntegrityError:  # concurrent duplicate submit — return the existing row
            s.rollback()
            dup = s.exec(
                select(Episode).where(
                    Episode.source_slug == inbox.slug, Episode.guid == url
                )
            ).first()
            return dup.id if dup else 0
        s.refresh(ep)
        ep_id = ep.id
    spawn(process_episode(ep_id, inbox))
    return ep_id


def _audio_made_at(ep: Episode) -> datetime:
    """When this episode's current audio was rendered. A redo keeps
    created_at, so a restored course part would otherwise be archived again
    the very next night."""
    try:
        made = datetime.fromisoformat(json.loads(ep.provenance)["generated_at"])
    except (ValueError, KeyError, TypeError):
        made = ep.created_at
    return made if made.tzinfo else made.replace(tzinfo=UTC)


async def cleanup_old_episodes(retention_days: int) -> int:
    cutoff = utcnow() - timedelta(days=retention_days)
    # Course parts keep their text: the script is the personal, expensive
    # part and redo can re-narrate it. Only the MP3 is worth reclaiming.
    keep_text = {s.slug for s in load_config().sources if s.type == "learning"}
    removed = archived = 0
    with db.session() as s:
        old = s.exec(select(Episode).where(
            Episode.created_at < cutoff, Episode.status != "archived",
        )).all()
        for ep in old:
            if ep.source_slug in keep_text:
                if ep.status != "ready" or _audio_made_at(ep) >= cutoff:
                    continue
                if ep.audio_file:
                    (MEDIA_DIR / ep.audio_file).unlink(missing_ok=True)
                ep.audio_file, ep.audio_bytes, ep.audio_seconds = "", 0, 0
                ep.status = "archived"
                s.add(ep)
                archived += 1
                continue
            if ep.audio_file:
                (MEDIA_DIR / ep.audio_file).unlink(missing_ok=True)
            s.delete(ep)
            removed += 1
        s.commit()
    if removed or archived:
        log.info("cleanup: removed %d, archived %d episodes older than %d days",
                 removed, archived, retention_days)
    return removed + archived


async def cleanup_orphaned_media(min_age_seconds: int = 3600) -> int:
    """Delete media files no episode's audio_file points to.

    Redo never unlinks the file it replaces (it just overwrites audio_file
    with the new one), so every redo leaves its old mp3 behind. Files younger
    than min_age_seconds are left alone — synthesize() writes the file before
    the DB commit that references it, and a sweep landing in that gap would
    delete audio a listener is about to be served.
    """
    if not MEDIA_DIR.is_dir():
        return 0
    with db.session() as s:
        referenced = {row for row in s.exec(select(Episode.audio_file)).all() if row}
    referenced.add(monitor.ALERT_AUDIO)  # the health alert's tone has no episode row
    cutoff = time.time() - min_age_seconds
    removed = 0
    for path in MEDIA_DIR.iterdir():
        if not path.is_file() or path.name in referenced:
            continue
        if path.stat().st_mtime >= cutoff:
            continue
        path.unlink(missing_ok=True)
        removed += 1
    if removed:
        log.info("cleanup: removed %d orphaned media files", removed)
    return removed
