import pytest

import blogs
import common
import feedfinder

TEXT = " ".join(["Wort"] * 400)


def rss(title, link, items):
    entries = "".join(f"<item><title>T</title><link>{url}</link><description>{text}</description></item>"
                      for url, text in items)
    return f"<rss version='2.0'><channel><title>{title}</title><link>{link}</link>{entries}</channel></rss>"


def html(*feeds):
    return "<html><head>" + "".join(
        f'<link rel="alternate" type="{type_}" title="{title}" href="{href}">' for type_, title, href in feeds) + "</head></html>"


RSS_TYPE = "application/rss+xml"


@pytest.fixture
def web(monkeypatch):
    """Fake web: {url: content}; the requested URLs are in web.requested."""
    class Web(dict):
        requested = []
    pages = Web()
    pages.requested = []

    def fetch_url(url):
        pages.requested.append(url)
        if url not in pages:
            response = feedfinder.requests.Response()
            response.status_code = 404
            raise feedfinder.requests.HTTPError("404", response=response)
        return feedfinder.Page(url, pages[url].encode())
    monkeypatch.setattr(feedfinder, "fetch_url", fetch_url)
    return pages


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "DB_PATH", str(tmp_path / "nsm.db"))
    connection = blogs.open_db()
    yield connection
    connection.close()


def add_blog(db, web, host, articles=1, path=""):
    """Save articles from a blog with a feed at https://host/path/feed; returns its id."""
    feed = f"https://{host}{path}/feed"
    web[feed] = rss(f"Blog {host}{path}", f"https://{host}{path}/", [(f"https://{host}{path}/x", "Kurz")])
    for i in range(articles):
        blog_id = blogs.record_article(db, f"https://{host}{path}/{i}", html((RSS_TYPE, "Feed", feed)))
    return blog_id


def titles(entries):
    return [entry["title"] for entry in entries]


# ---------- Finding the main feed ----------

def candidates(page, url):
    return [feed for feed, _, _ in feedfinder.feed_candidates(page, url, deadline=0)]


def test_main_feed_comes_first_without_comment_and_json_feeds():
    page = html((RSS_TYPE, "Blog » Kommentar-Feed", "/kommentarfeed"),
                (RSS_TYPE, "Comments", "/comments/feed/"),
                (RSS_TYPE, "Blog » Flux", "/2026/artikel/feed/"),
                ("application/feed+json", "JSON", "/feed.json"),
                (RSS_TYPE, "Blog » Feed", "/feed/"))
    assert candidates(page, "https://x.example/2026/artikel/") == [
        "https://x.example/feed/", "https://x.example/2026/artikel/feed/"]


def suggested_urls(db):
    return [blog["url"] for blog in blogs.overview(db, [])["suggestions"]]


def test_homepage_in_a_subfolder(db, web, monkeypatch):
    web["https://x.example/"] = html((RSS_TYPE, "Feed", "https://x.example/blog/feed/"))
    web["https://x.example/blog/feed/"] = rss("X", "https://x.example/blog/", [])
    fetch = feedfinder.fetch_url
    monkeypatch.setattr(feedfinder, "fetch_url", lambda url: fetch(url)._replace(url="https://x.example/blog/")
                        if url == "https://x.example/" else fetch(url))
    blogs.record_article(db, "https://x.example/artikel", "<html></html>")
    assert suggested_urls(db) == ["https://x.example/blog/feed/"]


def test_saved_start_page_of_a_blog(db, web):
    web["https://x.example/blog/feed/"] = rss("X", "https://x.example/blog/", [])
    blogs.record_article(db, "https://x.example/blog/", html((RSS_TYPE, "Feed", "/blog/feed/")))
    assert suggested_urls(db) == ["https://x.example/blog/feed/"]


def test_comment_feed_of_the_article_is_rejected_by_its_title(db, web):
    web["https://x.example/a/feed/"] = rss("Kommentare zu: A", "https://x.example/a/", [])
    assert blogs.record_article(db, "https://x.example/a/", html((RSS_TYPE, "Feed", "/a/feed/"))) is None


def test_blog_with_comment_in_its_name(db, web):
    web["https://x.example/feed"] = rss("Der Kommentar", "https://x.example/", [])
    assert blogs.record_article(db, "https://x.example/a", html((RSS_TYPE, "Der Kommentar » Feed", "/feed")))


def test_feed_only_with_trailing_slash(db, web):
    web["https://x.example/feed/"] = rss("X", "https://x.example/", [])
    blogs.record_article(db, "https://x.example/a", "<html></html>")
    assert suggested_urls(db) == ["https://x.example/feed/"]


def test_feed_content_is_never_opened_as_a_file(tmp_path):
    secret = tmp_path / "local.xml"
    secret.write_text(rss("Lokale Datei", "https://x.example/", []))
    assert feedfinder.parse_feed(feedfinder.Page("https://x.example/feed", str(secret).encode())) is None


def test_user_folder_never_gets_the_feed_of_the_host(db, web):
    web["https://host.example/"] = html((RSS_TYPE, "Host", "/news.xml"))
    web["https://host.example/news.xml"] = web["https://host.example/feed"] = rss("Host", "https://host.example/", [])
    assert blogs.record_article(db, "https://host.example/~anna/post", "<html></html>") is None
    web["https://host.example/~anna/"] = html((RSS_TYPE, "Anna", "rss.xml"))
    web["https://host.example/~anna/rss.xml"] = rss("Anna", "https://host.example/~anna/", [])
    assert blogs.record_article(db, "https://host.example/~anna/post", "<html></html>")
    assert suggested_urls(db) == ["https://host.example/~anna/rss.xml"]


def test_search_stops_after_the_time_limit(db, web, monkeypatch):
    monkeypatch.setattr(blogs, "MAX_SEARCH_TIME", -1)
    assert blogs.record_article(db, "https://x.example/a/b", html((RSS_TYPE, "Feed", "/feed"))) is None
    assert web.requested == []


def test_dripping_server_is_given_up(monkeypatch):
    import time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    class Drip(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(50):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(.2)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Drip)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(feedfinder, "MAX_DOWNLOAD_TIME", 1)
    start = time.monotonic()
    with pytest.raises(feedfinder.requests.Timeout):
        feedfinder.fetch_url(f"http://127.0.0.1:{server.server_port}/")
    assert time.monotonic() - start < 3
    time.sleep(.5)
    assert not [t for t in threading.enumerate() if "(run)" in t.name]  # the download was ended too


def test_article_without_feed_link_uses_the_homepage(db, web):
    web["https://x.example/"] = html((RSS_TYPE, "Feed", "/blog.xml"))
    web["https://x.example/blog.xml"] = rss("X", "https://x.example/", [])
    assert blogs.record_article(db, "https://x.example/artikel", "<html></html>")
    assert blogs.overview(db, [])["suggestions"][0]["url"] == "https://x.example/blog.xml"


def test_broken_feed_link_falls_through_to_the_next(db, web):
    web["https://x.example/ok"] = rss("X", "https://x.example/", [])
    blogs.record_article(db, "https://x.example/a", html((RSS_TYPE, "A", "/kaputt"), (RSS_TYPE, "B", "/ok")))
    assert blogs.overview(db, [])["suggestions"][0]["url"] == "https://x.example/ok"


def test_page_without_any_feed_is_not_recorded(db, web):
    assert blogs.record_article(db, "https://x.example/a", "<html></html>") is None
    assert blogs.record_article(db, "about:neterror", "<html></html>") is None
    assert blogs.overview(db, []) == {"suggestions": [], "dismissed": []}


# ---------- Counting ----------

def test_articles_are_counted_once(db, web):
    feed = html((RSS_TYPE, "Feed", "https://x.example/feed"))
    web["https://x.example/feed"] = rss("X", "https://x.example/", [])
    for url in ("https://x.example/1", "https://x.example/1?utm_source=y#z", "https://x.example/2"):
        blogs.record_article(db, url, feed)
    assert [b["found"] for b in blogs.overview(db, [])["suggestions"]] == [2]


def test_spellings_of_a_feed_url_are_one_blog(db, web):
    for feed in ("https://www.x.example/feed/", "http://x.example/feed"):
        web[feed] = rss("X", "https://x.example/", [])
        blogs.record_article(db, "https://x.example/" + feed[:5], html((RSS_TYPE, "Feed", feed)))
    assert [b["found"] for b in blogs.overview(db, [])["suggestions"]] == [2]


def test_guessed_full_text_is_corrected_then_kept(db, web):
    feed = html((RSS_TYPE, "Feed", "https://x.example/feed"))
    short = " ".join(["Wort"] * 70)
    web["https://x.example/feed"] = rss("X", "https://x.example/", [("https://x.example/1", TEXT)] + [
        (f"https://x.example/{i}", short) for i in range(2, 6)])
    fulltext = lambda: blogs.overview(db, [])["suggestions"][0]["fulltext"]
    blogs.record_article(db, "https://x.example/alt", feed, TEXT)
    assert fulltext() is None
    blogs.record_article(db, "https://x.example/1", feed, TEXT)
    assert fulltext() is True and len(web.requested) == 2
    # certain now, so the feed isn't downloaded again
    blogs.record_article(db, "https://x.example/2", feed, TEXT)
    assert fulltext() is True and len(web.requested) == 2


# ---------- Suggestions ----------

def test_most_found_first_and_subscribed_left_out(db, web):
    add_blog(db, web, "a.example", 1)
    add_blog(db, web, "b.example", 3)
    add_blog(db, web, "c.example", 2)
    assert titles(blogs.overview(db, ["http://www.c.example/feed/"])["suggestions"]) == ["Blog b.example", "Blog a.example"]


def test_subscribed_in_the_other_format_is_left_out(db, web):
    web["https://x.example/rss"] = rss("X", "https://x.example/", [])
    page = html((RSS_TYPE, "RSS", "/rss"), ("application/atom+xml", "Atom", "/atom.xml"), (RSS_TYPE, "Sport", "/sport"))
    blogs.record_article(db, "https://x.example/1", page)
    assert blogs.overview(db, ["https://x.example/atom.xml"])["suggestions"] == []
    assert len(blogs.overview(db, ["https://x.example/sport"])["suggestions"]) == 1  # a different feed


def test_section_feed_in_the_other_format_is_a_different_feed(db, web):
    web["https://x.example/rss"] = rss("X", "https://x.example/", [])
    blogs.record_article(db, "https://x.example/1", html(
        (RSS_TYPE, "RSS", "/rss"), ("application/atom+xml", "Atom", "/atom"), ("application/atom+xml", "Sport", "/sport.atom")))
    assert len(blogs.overview(db, ["https://x.example/sport.atom"])["suggestions"]) == 1
    assert blogs.overview(db, ["https://x.example/atom"])["suggestions"] == []


def test_subscribed_at_the_redirect_target_is_left_out(db, web, monkeypatch):
    web["https://x.example/feed"] = rss("X", "https://x.example/", [])
    fetch = feedfinder.fetch_url
    monkeypatch.setattr(feedfinder, "fetch_url", lambda url: fetch(url)._replace(url="https://x.example/feed.xml"))
    blogs.record_article(db, "https://x.example/1", html((RSS_TYPE, "RSS", "/feed")))
    assert suggested_urls(db) == ["https://x.example/feed"]
    assert blogs.overview(db, ["https://x.example/feed.xml"])["suggestions"] == []


def test_dismissed_blog_stays_away_until_restored(db, web):
    blog_id = add_blog(db, web, "news.example", 2)
    assert blogs.set_dismissed(db, blog_id, True)
    assert add_blog(db, web, "news.example", 5) == blog_id
    overview = blogs.overview(db, [])
    assert overview["suggestions"] == [] and titles(overview["dismissed"]) == ["Blog news.example"]
    # other feeds of the site, e.g. of a section
    add_blog(db, web, "news.example", 1, "/politik")
    assert blogs.overview(db, [])["suggestions"] == []
    blogs.set_dismissed(db, blog_id, False)
    assert titles(blogs.overview(db, [])["suggestions"]) == ["Blog news.example", "Blog news.example/politik"]


def test_dismissing_a_host_keeps_its_authors(db, web):
    blogs.set_dismissed(db, add_blog(db, web, "host.example"), True)
    add_blog(db, web, "host.example", 1, "/~anna")
    add_blog(db, web, "host.example", 1, "/politik")
    assert titles(blogs.overview(db, [])["suggestions"]) == ["Blog host.example/~anna"]


def test_other_addresses_of_a_known_feed_are_the_same_blog(db, web, monkeypatch):
    web["https://x.example/feed"] = web["https://x.example/feed.xml"] = web["https://x.example/atom.xml"] = rss("X", "", [])
    atom = ("application/atom+xml", "Atom", "/atom.xml")
    fetch = feedfinder.fetch_url
    monkeypatch.setattr(feedfinder, "fetch_url", lambda url: fetch(url)._replace(
        url="https://x.example/feed.xml" if url.endswith("/feed") else url))
    blogs.record_article(db, "https://x.example/1", html((RSS_TYPE, "RSS", "/feed"), atom))
    blogs.record_article(db, "https://x.example/2", html((RSS_TYPE, "RSS", "/feed.xml")))
    blogs.record_article(db, "https://x.example/3", html(atom))
    assert [(b["url"], b["found"]) for b in blogs.overview(db, [])["suggestions"]] == [("https://x.example/feed", 3)]


@pytest.mark.parametrize("error", [feedfinder.requests.Timeout, feedfinder.requests.ConnectionError])
@pytest.mark.parametrize("linked_by_article", [True, False])
def test_outage_of_the_main_feed_does_not_record_a_section(db, web, monkeypatch, error, linked_by_article):
    web["https://x.example/sport/feed"] = rss("Sport", "https://x.example/sport/", [])
    fetch = feedfinder.fetch_url

    def broken(url):
        if url == "https://x.example/feed":
            raise error("gestört")
        return fetch(url)
    monkeypatch.setattr(feedfinder, "fetch_url", broken)
    page = html((RSS_TYPE, "Feed", "/feed"), (RSS_TYPE, "Sport", "/sport/feed"))
    web["https://x.example/"] = page
    assert blogs.record_article(db, "https://x.example/1", page if linked_by_article else "<html></html>") is None


def test_feed_link_with_a_space():
    assert feedfinder.linked_feeds(html((RSS_TYPE, "F", "/my feed.xml")), "https://x.example/") == [
        {"url": "https://x.example/my%20feed.xml", "title": "F"}]


def test_dismissing_one_author_keeps_others_on_the_same_host(db, web):
    blogs.set_dismissed(db, add_blog(db, web, "medium.example", 1, "/@a"), True)
    add_blog(db, web, "medium.example", 1, "/@ab")
    assert titles(blogs.overview(db, [])["suggestions"]) == ["Blog medium.example/@ab"]


# ---------- Full text ----------

def entries(*texts):
    return feedfinder.feedparser.parse(
        rss("X", "https://x.example/", [(f"https://x.example/{i}", text) for i, text in enumerate(texts)])).entries


def test_full_text_guess_from_the_entries():
    assert feedfinder.guess_full_text(entries(TEXT, TEXT)) is True
    assert feedfinder.guess_full_text(entries("Anfang […]", "Noch einer […] Der Beitrag erschien zuerst auf X.")) is False
    assert feedfinder.guess_full_text(entries("Kurz", "Kurz", "Kurz")) is False
    assert feedfinder.guess_full_text(entries(" ".join(["Wort"] * 150))) is None
    assert feedfinder.guess_full_text([]) is None


def test_teaser_of_a_paywalled_article_is_not_full_text():
    teaser = " ".join(["Wort"] * 120)
    assert feedfinder.compare_with_article(entries(teaser + " […]"), "https://x.example/0", teaser) is None
    assert feedfinder.guess_full_text(entries(teaser + " […]")) is False


def test_full_text_compares_with_the_saved_article():
    short = " ".join(["Wort"] * 120)
    feed = entries(short)
    assert feedfinder.compare_with_article(feed, "https://x.example/0?utm_source=a", short) is None  # too short to be sure
    assert feedfinder.compare_with_article(feed, "https://x.example/0", TEXT) is False
    assert feedfinder.compare_with_article(entries(TEXT), "http://www.x.example/0/?utm_source=a", TEXT) is True
    assert feedfinder.compare_with_article(feed, "https://x.example/anderer", TEXT) is None


# ---------- Web interface ----------

@pytest.fixture
def client(app_module, db, monkeypatch, tmp_path):
    monkeypatch.setattr(common, "FEEDS_PATH", str(tmp_path / "feeds.cfg"))
    (tmp_path / "feeds.cfg").write_text("# Kommentar\n[Alt]\nurl: https://alt.example/a%20b\nactive: True\n")
    monkeypatch.setattr(app_module, "create_missing_feed_folders", lambda: (["INBOX/Blogs"], None))
    client = app_module.app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = "Basic YWRtaW46dGVzdA=="  # admin:test
    client.environ_base["HTTP_X_CSRF_TOKEN"] = app_module.CSRF_TOKEN
    return client


def test_subscribe_writes_feeds_cfg(client, db, web, tmp_path):
    blog_id = add_blog(db, web, "x.example")
    response = client.post(f"/api/blogs/{blog_id}/subscribe", json={"name": "Mein  Blog", "folder": "INBOX/Blogs", "fulltext": True})
    assert response.status_code == 200 and response.json["created_folders"] == ["INBOX/Blogs"]
    text = (tmp_path / "feeds.cfg").read_text()
    assert text.startswith("# Kommentar\n[Alt]") and text.endswith("\n\n" + response.json["section"])
    feeds = common.load_feeds(str(tmp_path / "feeds.cfg"))
    assert dict(feeds["Mein Blog"]) == {"url": "https://x.example/feed", "fulltext": "True", "active": "True",
                                        "imap-mailbox": "INBOX/Blogs"}
    assert client.get("/api/blogs").json["suggestions"] == []
    assert client.post(f"/api/blogs/{blog_id}/subscribe", json={"name": "Nochmal"}).status_code == 409


@pytest.mark.parametrize("name, status", [("", 400), ("a]\n[b", 400), ("default", 400), ("ALT", 409)])
def test_subscribe_rejects_bad_names(client, db, web, tmp_path, name, status):
    before = (tmp_path / "feeds.cfg").read_text()
    assert client.post(f"/api/blogs/{add_blog(db, web, 'x.example')}/subscribe", json={"name": name}).status_code == status
    assert (tmp_path / "feeds.cfg").read_text() == before


def test_dismiss_and_restore_via_the_api(client, db, web):
    blog_id = add_blog(db, web, "x.example")
    assert client.post(f"/api/blogs/{blog_id}/dismiss").status_code == 200
    assert [b["id"] for b in client.get("/api/blogs").json["dismissed"]] == [blog_id]
    assert client.post(f"/api/blogs/{blog_id}/restore").status_code == 200
    assert [b["id"] for b in client.get("/api/blogs").json["suggestions"]] == [blog_id]
    assert client.post("/api/blogs/999/dismiss").status_code == 404


def test_preview_is_plain_text_without_unsafe_links(client, db, web):
    blog_id = add_blog(db, web, "x.example")
    web["https://x.example/feed"] = rss("X", "https://x.example/", [
        ("javascript:alert(1)", "&lt;p&gt;Hallo&lt;/p&gt;&lt;script&gt;boese()&lt;/script&gt;")])
    entry = client.get(f"/api/blogs/{blog_id}/preview").json["entries"][0]
    assert entry["text"] == "Hallo" and entry["link"] is None
    del web["https://x.example/feed"]
    assert client.get(f"/api/blogs/{blog_id}/preview").status_code == 502


def test_stale_page_does_not_remove_a_new_subscription(client, app_module, monkeypatch, tmp_path):
    for name in ("CONFIG_PATH", "CRONTAB_PATH"):
        monkeypatch.setattr(app_module, name, str(tmp_path / name))
    for name in ("FILTER_PATH", "KILLFILE_PATH"):
        monkeypatch.setattr(common, name, str(tmp_path / name))
    feeds = tmp_path / "feeds.cfg"
    old = feeds.read_text()
    feeds.write_text(old + "\n[Neu]\nurl = https://neu.example/feed\n")
    new = feeds.read_text()
    # only the filter was edited: it is saved, and the newer feeds stay
    assert client.post("/", data={"feeds": old, "feeds_base": old, "filter": "wort"}).status_code == 200
    assert feeds.read_text() == new and (tmp_path / "FILTER_PATH").read_text() == "wort"
    # both edited: nothing is saved
    assert client.post("/", data={"feeds": old + "#x", "feeds_base": old, "filter": "y"}).status_code == 409
    assert feeds.read_text() == new and (tmp_path / "FILTER_PATH").read_text() == "wort"
    # up to date
    assert client.post("/", data={"feeds": old, "feeds_base": new, "filter": "y"}).status_code == 200
    assert feeds.read_text() == old
