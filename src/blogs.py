# -*- coding: utf-8 -*-
"""Blog discovery: remembers the feeds of the blogs that read-later articles come from, so the
Discover tab can suggest blogs the user often saves articles from. pocket-ersatz.py records the
articles, app.py shows the suggestions."""

import re
import time

import requests
from bs4 import BeautifulSoup

import common
import feedfinder
from feedfinder import feed_key, host_and_path

MAX_SEARCH_TIME = 60  # seconds; no further download is started for an article after that
MAX_ALIASES = 20


def open_db():
    db = common.connect_db()
    db.execute("""CREATE TABLE IF NOT EXISTS blogs (
        id INTEGER PRIMARY KEY,
        feed_key TEXT NOT NULL UNIQUE,
        feed_url TEXT NOT NULL,
        title TEXT NOT NULL,
        site_url TEXT,
        fulltext INTEGER,
        fulltext_certain INTEGER NOT NULL DEFAULT 0,
        aliases TEXT NOT NULL DEFAULT '',
        dismissed INTEGER NOT NULL DEFAULT 0)""")
    # One row per saved article, so an article that is saved or tried again counts only once
    db.execute("""CREATE TABLE IF NOT EXISTS blog_articles (
        blog_id INTEGER NOT NULL REFERENCES blogs (id),
        article TEXT NOT NULL,
        found_at TEXT DEFAULT (datetime('now', 'localtime')),
        PRIMARY KEY (blog_id, article))""")
    db.commit()
    return db


def _site_url(parsed, article_url):
    """Address of the blog from its feed, or None if it isn't on the article's host."""
    site = (parsed.feed.get("link") or "").strip()
    if not feedfinder.is_web_url(site) or host_and_path(site)[0] != host_and_path(article_url)[0]:
        return None
    return site


def _title(parsed, feed_url):
    title = " ".join(BeautifulSoup(parsed.feed.get("title") or "", "html.parser").get_text().split())
    return title[:200] or host_and_path(feed_url)[0]


def _find_by_url(db, *urls):
    """(id, whether fulltext is certain) of the blog known under one of the URLs, or None."""
    keys = {feed_key(url) for url in urls}
    for blog_id, url, aliases, certain in db.execute("SELECT id, feed_url, aliases, fulltext_certain FROM blogs ORDER BY id"):
        if keys.intersection(map(feed_key, _feed_urls(url, aliases))):
            return blog_id, certain
    return None


def _save_blog(db, known, url, parsed, article_url, article_text):
    """Add the blog of a feed, or update whether the known one has the full text. A comparison
    with a saved article replaces a guess, but not the other way round. Returns the blog's id."""
    fulltext = feedfinder.compare_with_article(parsed.entries, article_url, article_text)
    certain = fulltext is not None
    if not certain:
        fulltext = feedfinder.guess_full_text(parsed.entries)
    with db:
        if known:
            db.execute("UPDATE blogs SET fulltext = COALESCE(?, fulltext), fulltext_certain = ? "
                       "WHERE id = ? AND NOT fulltext_certain", (fulltext, certain, known[0]))
            return known[0]
        return db.execute("INSERT INTO blogs (feed_key, feed_url, title, site_url, fulltext, fulltext_certain) "
                          "VALUES (?, ?, ?, ?, ?, ?)", (feed_key(url), url, _title(parsed, url),
                                                        _site_url(parsed, article_url), fulltext, certain)).lastrowid


def _is_temporary(error, url, article_url):
    """Whether a failed download probably works again later. The article's host has just
    answered, so a dropped connection to it is temporary; another host may be gone for good."""
    if isinstance(error, requests.ConnectionError) and not isinstance(error, requests.exceptions.SSLError) \
            and host_and_path(url)[0] == host_and_path(article_url)[0]:
        return True
    status = getattr(getattr(error, "response", None), "status_code", 0)
    return isinstance(error, requests.Timeout) or status == 429 or status >= 500


def _find_blog(db, article_url, html, article_text):
    """Returns (blog id, further URLs of the same feed), or (None, []): the feed in other
    formats and the address it redirects to."""
    deadline = time.monotonic() + MAX_SEARCH_TIME
    tried = set()
    for url, aliases, linked in feedfinder.feed_candidates(html, article_url, deadline):
        if url in tried:
            continue
        known = _find_by_url(db, url, *aliases)
        if known and known[1]:
            return known[0], [url, *aliases]  # nothing left to find out, no need to download the feed
        if time.monotonic() > deadline:
            break
        tried.add(url)
        try:
            page = feedfinder.fetch_url(url)
            parsed = feedfinder.parse_feed(page)
        except requests.RequestException as e:
            print(f"Feed {url} could not be loaded: {e}")
            if not known and linked and _is_temporary(e, url, article_url):
                break  # the next one may be the feed of a section; rather miss this article
            parsed = None
        if parsed is not None and not feedfinder.COMMENT_TITLE.search(parsed.feed.get("title") or ""):
            known = known or _find_by_url(db, page.url)
            return _save_blog(db, known, url, parsed, article_url, article_text), [url, *aliases, page.url]
        if known:
            return known[0], [url, *aliases]  # only temporarily unavailable
    return None, []


def _add_aliases(db, blog_id, urls):
    """Remember further URLs under which the user may already have subscribed to the feed."""
    url, aliases = db.execute("SELECT feed_url, aliases FROM blogs WHERE id = ?", (blog_id,)).fetchone()
    aliases = list(dict.fromkeys(a for a in [*aliases.split("\n"), *urls] if a and a != url))
    db.execute("UPDATE blogs SET aliases = ? WHERE id = ?", ("\n".join(aliases[:MAX_ALIASES]), blog_id))


def record_article(db, article_url, html, article_text=None):
    """Find the feed of the blog a saved article comes from and count the article for it.
    Returns the id of the blog or None if no feed was found."""
    if not feedfinder.is_web_url(article_url):
        return None
    blog_id, aliases = _find_blog(db, article_url, html, article_text)
    if blog_id is not None:
        with db:
            db.execute("INSERT INTO blog_articles (blog_id, article) VALUES (?, ?) "
                       "ON CONFLICT (blog_id, article) DO UPDATE SET found_at = excluded.found_at",
                       (blog_id, common.normalize_url(article_url)))
            _add_aliases(db, blog_id, aliases)
    return blog_id


def _is_below(url, site):
    """Whether url is the site or a page of it: https://x.org/politics is below https://x.org/,
    but https://medium.com/@b is not below https://medium.com/@a, and as another author's blog
    not below https://medium.com/ either."""
    host, path = host_and_path(url)
    site_host, site_path = host_and_path(site)
    if host != site_host or not (path + "/").startswith(site_path + "/"):
        return False
    return bool(site_path) or not feedfinder.USER_FOLDER.match(path.lstrip("/"))


def _feed_urls(url, aliases):
    return [u for u in [url, *aliases.split("\n")] if u]


def overview(db, subscribed_urls):
    """{'suggestions', 'dismissed'}: the found blogs, most saved articles first. Blogs that are
    already in feeds.cfg are left out, and so are further feeds of a dismissed site: news sites
    often link a different feed in each section."""
    subscribed = {feed_key(url) for url in subscribed_urls}
    rows = db.execute("""SELECT id, feed_url, aliases, title, site_url, fulltext, dismissed,
                                COUNT(article) AS found, MAX(found_at) AS last_found
                         FROM blogs JOIN blog_articles ON blog_id = id
                         GROUP BY id ORDER BY found DESC, last_found DESC""").fetchall()
    dismissed_sites = [site for _, _, _, _, site, _, dismissed, _, _ in rows if dismissed and site]
    result = {"suggestions": [], "dismissed": []}
    for blog_id, url, aliases, title, site, fulltext, dismissed, found, last_found in rows:
        urls = _feed_urls(url, aliases)
        if subscribed.intersection(map(feed_key, urls)):
            continue
        if not dismissed and any(_is_below(site or url, other) for other in dismissed_sites):
            continue
        result["dismissed" if dismissed else "suggestions"].append({
            "id": blog_id, "url": url, "feed_urls": urls, "title": title, "site_url": site,
            "fulltext": None if fulltext is None else bool(fulltext),
            "found": found, "last_found": last_found,
        })
    return result


def feed_of(db, blog_id):
    """(feed URL, feed keys under which it may already be subscribed), or None."""
    row = db.execute("SELECT feed_url, aliases FROM blogs WHERE id = ?", (blog_id,)).fetchone()
    return (row[0], [feed_key(url) for url in _feed_urls(*row)]) if row else None


def set_dismissed(db, blog_id, dismissed):
    """Returns False if there is no such blog."""
    with db:
        return db.execute("UPDATE blogs SET dismissed = ? WHERE id = ?", (int(dismissed), blog_id)).rowcount > 0


# ---------- Preview ----------

PREVIEW_ENTRIES = 5
PREVIEW_CHARS = 20_000


def preview(url):
    """The newest entries of a feed as plain text, or None if there is no feed at url."""
    parsed = feedfinder.parse_feed(feedfinder.fetch_url(url))
    if parsed is None:
        return None
    entries = []
    for entry in parsed.entries[:PREVIEW_ENTRIES]:
        text = re.sub(r"^## ", "", feedfinder.entry_text(entry), flags=re.M)
        link = entry.get("link") or ""
        entries.append({
            "title": BeautifulSoup(entry.get("title") or "", "html.parser").get_text().strip(),
            "link": link if feedfinder.is_web_url(link) else None,
            "date": entry.get("published") or entry.get("updated"),
            "words": len(text.split()),
            "text": text[:PREVIEW_CHARS],
        })
    return entries


# ---------- Subscribing ----------

def feeds_cfg_section(name, url, folder, fulltext):
    """The section of feeds.cfg for a feed, in the format of the Feeds tab."""
    return (f"[{name}]\nurl = {url}\nfulltext = {bool(fulltext)}\nactive = True\n"
            f"imap-mailbox = {folder}\n")
