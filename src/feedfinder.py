# -*- coding: utf-8 -*-
"""Finds the RSS/Atom feeds of web pages and tells whether a feed contains the full articles.
Used by the web app ("Find feed", Discover tab) and by pocket-ersatz.py (via blogs.py)."""

import io
import re
import statistics
import threading
import time
from collections import namedtuple
from urllib.parse import urljoin, urlparse

import feedparser
import requests
from bs4 import BeautifulSoup

import common
import mailtext

# no JSON feeds, nsm.py can't read them
FEED_TYPES = {'application/rss+xml', 'application/atom+xml', 'application/rdf+xml',
              'application/x-rss+xml', 'text/xml', 'application/xml'}
# tried if the page doesn't link a feed
COMMON_FEED_PATHS = ['/feed', '/rss', '/feed.xml', '/rss.xml', '/atom.xml', '/index.xml', '/feed/']
DISCOVERY_TIMEOUT = 15  # seconds without an answer
MAX_DOWNLOAD_TIME = 30  # seconds for a whole page or feed
MAX_DOWNLOAD_BYTES = 15_000_000

Page = namedtuple('Page', 'url content')


def is_web_url(url):
    """http(s) URL without whitespace, so it can be written into feeds.cfg."""
    try:
        parts = urlparse(url)
    except ValueError:
        return False
    return parts.scheme.lower() in ('http', 'https') and bool(parts.netloc) and not re.search(r'\s', url)


def _download(url, deadline, result):
    for user_agent in ('Mozilla/5.0', 'nsm-feedreader/1.0'):
        with requests.get(url, headers={'User-Agent': user_agent}, timeout=DISCOVERY_TIMEOUT, stream=True) as response:
            result['response'] = response
            # some sites block the browser User-Agent but allow feed readers, see nsm.fetch_feed
            if response.status_code in (403, 419, 429) and user_agent == 'Mozilla/5.0':
                continue
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_content(65536):
                content += chunk
                if len(content) > MAX_DOWNLOAD_BYTES or time.monotonic() > deadline:
                    raise requests.RequestException(f'{url} is too large or too slow')
            return Page(response.url, bytes(content))


def host_and_path(url):
    """Host without www. and path without the last slash."""
    parts = urlparse(url)
    return parts.netloc.lower().removeprefix("www."), parts.path.rstrip("/")


def feed_key(url):
    """The same for spellings of a URL that differ in http/https, www. or the last slash."""
    try:
        host, path = host_and_path(url.strip())
        query = urlparse(url.strip()).query
    except ValueError:
        return url
    return host + path + (f"?{query}" if query else "")


def fetch_url(url):
    """Download a page or feed; returns a Page with the final URL after redirects.

    The timeout of requests starts again with every received byte, so a server that sends
    very slowly could block the caller for hours. The download therefore runs in a thread
    that is given up after MAX_DOWNLOAD_TIME."""
    result = {}

    def run():
        try:
            result['page'] = _download(url, time.monotonic() + MAX_DOWNLOAD_TIME, result)
        except Exception as e:
            result['error'] = e

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(MAX_DOWNLOAD_TIME)
    if 'error' in result:
        raise result['error']
    if 'page' not in result:
        if 'response' in result:
            try:
                result['response'].raw.shutdown()  # ends the read, so the thread stops too
            except Exception:
                pass  # it has just finished by itself
        raise requests.Timeout(f'{url} took longer than {MAX_DOWNLOAD_TIME} seconds')
    return result['page']


def parse_feed(page):
    """The parsed feed if the page is one, else None."""
    # BytesIO: feedparser would take plain bytes for a file name first and open that file
    parsed = feedparser.parse(io.BytesIO(page.content))
    if parsed.get('version') and (parsed.entries or parsed.feed.get('title')):
        return parsed
    return None


def as_feed(page):
    """{'url', 'title'} if the page is a feed, else None."""
    parsed = parse_feed(page)
    return {'url': page.url, 'title': parsed.feed.get('title', '')} if parsed else None


def linked_feeds(html, url, types=FEED_TYPES):
    """The feeds a page links with <link rel="alternate">, as [{'url', 'title'}]."""
    found = []
    soup = BeautifulSoup(html, 'html.parser')
    for link in soup.find_all('link', href=True):
        rel = [r.lower() for r in (link.get('rel') or [])]
        if 'alternate' in rel and (link.get('type') or '').split(';')[0].strip().lower() in types:
            try:
                href = re.sub(r'\s', '%20', urljoin(url, link['href'].strip()))
            except ValueError:
                continue  # e.g. "http://[broken"
            if is_web_url(href) and all(f['url'] != href for f in found):
                found.append({'url': href, 'title': (link.get('title') or '').strip()})
    return found


def feed_at_common_paths(url):
    for path in COMMON_FEED_PATHS:
        try:
            feed = as_feed(fetch_url(urljoin(url, path)))
        except requests.RequestException:
            continue
        if feed:
            return feed
    return None


def discover_feeds(url):
    """Feeds for a URL: the URL itself if it is a feed, else the feeds the page links with
    <link rel="alternate">, else feeds at the usual paths."""
    page = fetch_url(url)
    feed = as_feed(page)
    if feed:
        return [feed]
    found = linked_feeds(page.content, page.url)
    if found:
        return found
    feed = feed_at_common_paths(page.url)
    return [feed] if feed else []


# ---------- The main feed of a blog ----------

COMMENT_PATH = re.compile(r'/comments?(?:[/._-]|$)', re.I)
# "Comments", "Comments on: Article", "Blog » Kommentar-Feed", but not a blog called "Der Kommentar"
COMMENT_TITLE = re.compile(r'^\W*(?:comments|kommentare|commentaires|comentarios)(?:\W*$|\s+(?:on|for|zu|für|sur|pour|en|de)\b)'
                           r'|\b(?:comments?|kommentare?)[\s-]+feed\b|\bflux des commentaires\b', re.I)
ATOM = {'application/atom+xml'}
USER_FOLDER = re.compile(r'^[~@]')  # https://host/~anna/..., https://host/@anna/...


def _main_feeds(html, url):
    """Linked feeds that aren't the comments."""
    return [feed['url'] for feed in linked_feeds(html, url)
            if not COMMENT_PATH.search(urlparse(feed['url']).path) and not COMMENT_TITLE.search(feed['title'])]


def _without_format(url):
    """What is left of a feed URL without the words for the format: the same for /rss.xml and
    /atom.xml, but not for /sport.atom."""
    parts = urlparse(url)
    name = re.sub(r'rss2?|atom|rdf|feeds?|xml|index|alt=', '', f'{parts.path}?{parts.query}'.lower())
    return parts.netloc.lower(), re.sub(r'[\W_]', '', name)


def _with_other_formats(urls, html, url):
    """Linked feeds as [(feed URL, URLs of the same feed in the other format, True)]: many sites offer their feed as
    RSS and as Atom."""
    atom = {feed['url'] for feed in linked_feeds(html, url, ATOM)}
    return [(feed, [other for other in urls if (other in atom) != (feed in atom)
                    and _without_format(other) == _without_format(feed)], True) for feed in urls]


def feed_candidates(html, url, deadline):
    """Yields (feed URL, other formats of it, whether a page links it or it is only a guess) for
    an article, the most likely main feed of the blog first. Only downloads further pages if the caller asks for more candidates, and
    none after the deadline (time.monotonic())."""
    path = urlparse(url).path.rstrip('/')
    feeds = _main_feeds(html, url)
    # WordPress links the comments of an article as <article URL>/feed/, so feeds below the page
    # come last. They can still be right: the start page https://x.org/blog/ links /blog/feed/
    below = [feed for feed in feeds if path and urlparse(feed).path.startswith(path + '/')]
    feeds = [feed for feed in feeds if feed not in below] + below
    yield from _with_other_formats(feeds, html, url)

    # The article doesn't link a (working) feed: try the start page of its folder and of the site
    folders = [part for part in path.split('/') if part]
    homes = [urljoin(url, f'/{folders[0]}/')] if folders and (len(folders) > 1 or USER_FOLDER.match(folders[0])) else []
    if folders and USER_FOLDER.match(folders[0]):
        base = homes[0]  # the feed of the whole host isn't this author's
    else:
        base = urljoin(url, '/')
        homes.append(base)
    for home in homes:
        if time.monotonic() > deadline:
            return
        try:
            page = fetch_url(home)
        except requests.RequestException:
            continue
        yield from _with_other_formats(_main_feeds(page.content, page.url), page.content, page.url)
    for common_path in COMMON_FEED_PATHS:
        if time.monotonic() > deadline:
            return
        yield base.rstrip('/') + common_path, [], False


# ---------- Full text or teaser ----------

# at the end of a teaser; the last characters only, since WordPress may add
# "Der Beitrag ... erschien zuerst auf ..." after it
TEASER_END = re.compile(r'\[\s*(?:…|\.\.\.)\s*\]|(?:…|\.\.\.)\W*$|\b(?:weiterlesen|read more|continue reading|mehr lesen)\b', re.I)
FULL_TEXT_WORDS = 250    # entries of this length are whole articles
LONGEST_TEASER_WORDS = 400
SHORT_TEASER_WORDS = 80  # a feed that has no longer entry only has teasers


def entry_text(entry):
    """Text of a feed entry; the same content nsm.py puts into the mail."""
    if entry.get('content') and entry.content[0].get('value'):
        html = entry.content[0].value
    else:
        html = entry.get('summary') or ''
    return mailtext.html_to_text(html)


def compare_with_article(entries, article_url, article_text):
    """Whether the feed contains the whole text of an article, whose text was extracted from
    the website: True, False, or None if the article isn't in the feed or it is unclear."""
    article_words = len((article_text or '').split())
    if article_words < 100:
        return None
    key = feed_key(common.normalize_url(article_url))
    for entry in entries:
        if entry.get('link') and feed_key(common.normalize_url(entry.link)) == key:
            text = entry_text(entry)
            share = len(text.split()) / article_words
            if share <= .5:
                return False
            # behind a paywall the website may have no more text than the teaser in the feed
            whole = article_words >= FULL_TEXT_WORDS and not TEASER_END.search(text[-200:])
            return True if share >= .7 and whole else None
    return None


def guess_full_text(entries):
    """Guess from the length of the entries and from endings like "[…]" or "Read more" whether
    the feed contains whole articles; None if unclear."""
    texts = [text for text in (entry_text(entry) for entry in entries[:10]) if text]
    if not texts:
        return False if entries else None
    lengths = [len(text.split()) for text in texts]
    median = statistics.median(lengths)
    truncated = sum(bool(TEASER_END.search(text[-200:])) for text in texts)
    if median < LONGEST_TEASER_WORDS and truncated > len(texts) / 2:
        return False
    if median >= FULL_TEXT_WORDS:
        return True
    if len(texts) >= 3 and max(lengths) <= SHORT_TEASER_WORDS:
        return False
    return None
