import pytest
import requests

URL = "https://example.com/a"
ARTICLE = b"<html><title>T</title><p>Artikeltext</p></html>"
ANUBIS = b'<html><head><script id="anubis_version" type="application/json">"v1"</script>' \
         b'<script id="anubis_challenge" type="application/json">{}</script></head><p>Loading...</p></html>'
ANUBIS_DENIED = b'<html><head><script id="anubis_version" type="application/json">"v1"</script></head></html>'
FASTLY = b"<html><head><title>Client Challenge</title></head></html>"


def make_response(status, content, url=URL):
    response = requests.Response()
    response.status_code, response._content, response.url = status, content, url
    return response


@pytest.fixture
def site(nsm, monkeypatch):
    """Fake site: answers maps the User-Agent to a response or exception; returns the User-Agents used."""
    def install(browser, feedreader=None):
        answers = {nsm.BROWSER_USER_AGENT: browser, nsm.FEEDREADER_USER_AGENT: feedreader}
        used = []

        def get(url, headers, timeout):
            used.append(headers["User-Agent"])
            answer = answers[used[-1]]
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(nsm.requests, "get", get)
        return used
    return install


def test_browser_user_agent_is_enough(nsm, site):
    used = site(make_response(200, ARTICLE, URL + "/final"))
    assert nsm.download_page(URL) == (ARTICLE, URL + "/final")
    assert used == [nsm.BROWSER_USER_AGENT]


@pytest.mark.parametrize("status, content", [
    (200, ANUBIS), (200, ANUBIS_DENIED), (200, FASTLY), (503, ANUBIS), (403, b"Forbidden"), (419, b""), (429, b"")])
def test_blocked_browser_falls_back_to_feedreader(nsm, site, status, content):
    used = site(make_response(status, content), make_response(200, ARTICLE, URL + "/final"))
    assert nsm.download_page(URL) == (ARTICLE, URL + "/final")
    assert used == [nsm.BROWSER_USER_AGENT, nsm.FEEDREADER_USER_AGENT]


@pytest.mark.parametrize("status, content", [(200, ANUBIS), (200, FASTLY), (403, b"Forbidden")])
def test_blocked_for_both_is_no_article(nsm, site, status, content):
    site(make_response(status, content), make_response(status, content))
    assert nsm.download_page(URL) == (None, URL)


def test_other_errors_are_not_retried(nsm, site):
    used = site(make_response(404, b"Not found"))
    assert nsm.download_page(URL) == (None, URL)
    assert used == [nsm.BROWSER_USER_AGENT]


def test_connection_error_is_no_article(nsm, site):
    site(requests.ConnectionError("down"))
    assert nsm.download_page(URL) == (None, URL)


def test_article_about_bot_checks_is_kept(nsm, site):
    article = b"<title>Client Challenge erkl\xc3\xa4rt</title><p>Anubis: &lt;script id=\"anubis_challenge\"&gt;</p>"
    used = site(make_response(200, article))
    assert nsm.download_page(URL) == (article, URL)
    assert used == [nsm.BROWSER_USER_AGENT]


def test_resolved_url_is_kept_if_the_second_request_fails(nsm, site):
    site(make_response(403, b"Forbidden", URL + "/final"), requests.Timeout("slow"))
    assert nsm.download_page(URL) == (None, URL + "/final")


FEED = b"<rss version='2.0'><channel><title>t</title><item><title>A</title><link>https://example.com/a</link></item>" \
       b"</channel></rss>"


@pytest.mark.parametrize("status, content", [(200, ANUBIS), (200, FASTLY), (403, b"Forbidden")])
def test_blocked_feed_falls_back_to_feedreader(nsm, site, status, content):
    used = site(make_response(status, content), make_response(200, FEED))
    assert [entry.title for entry in nsm.fetch_feed(URL).entries] == ["A"]
    assert used == [nsm.BROWSER_USER_AGENT, nsm.FEEDREADER_USER_AGENT]


def test_feed_blocked_for_both_is_reported(nsm, site):
    site(make_response(200, ANUBIS), make_response(200, ANUBIS))
    with pytest.raises(ValueError, match="bot check"):
        nsm.fetch_feed(URL)
