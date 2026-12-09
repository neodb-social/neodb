from typing import Any

from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber

from common.sentry import SENTRY_EXTRA_DENYLIST, before_breadcrumb, before_send


def _send(event: Any) -> Any:
    return before_send(event, {})


def test_before_send_drops_cookies_and_secret_query() -> None:
    event = {
        "request": {
            "url": "https://site.example/api/me?access_token=abc",
            "query_string": "access_token=abc&page=2",
            "cookies": {"neodbsid": "secret"},
            "headers": {"Cookie": "neodbsid=secret", "Accept": "text/html"},
        }
    }
    request = _send(event)["request"]
    assert "cookies" not in request
    assert request["headers"] == {"Cookie": "[Filtered]", "Accept": "text/html"}
    assert request["url"] == "https://site.example/api/me"
    assert request["query_string"] == ""


def test_before_send_keeps_clean_request() -> None:
    event = {
        "request": {
            "url": "https://site.example/search?q=dune",
            "query_string": "q=dune",
        }
    }
    assert _send(event) == {
        "request": {
            "url": "https://site.example/search?q=dune",
            "query_string": "q=dune",
        }
    }


def test_before_send_scrubs_transaction_spans() -> None:
    event = {
        "spans": [
            {"data": {"url": "https://api.example/x?key=k", "http.query": "key=k"}},
            {"data": {"url": "https://api.example/y", "http.query": "page=2"}},
            {"op": "db"},
        ]
    }
    spans = _send(event)["spans"]
    assert spans[0]["data"] == {"url": "https://api.example/x", "http.query": ""}
    assert spans[1]["data"] == {"url": "https://api.example/y", "http.query": "page=2"}


def test_before_breadcrumb_blanks_secret_query() -> None:
    for query in ("api_key=k", "a=1&token=t", "client_secret=s"):
        crumb = {"data": {"url": "https://api.example/a", "http.query": query}}
        assert before_breadcrumb(crumb, {})["data"]["http.query"] == ""
    crumb = {"data": {"url": "https://api.example/a?api_key=k"}}
    assert before_breadcrumb(crumb, {})["data"]["url"] == "https://api.example/a"


def test_before_breadcrumb_keeps_lookalike_keys() -> None:
    crumb = {
        "data": {"url": "https://api.example/a", "http.query": "monkey=1&tokens=2"}
    }
    assert before_breadcrumb(crumb, {}) == {
        "data": {"url": "https://api.example/a", "http.query": "monkey=1&tokens=2"}
    }
    assert before_breadcrumb({"message": "m"}, {}) == {"message": "m"}


def test_scrubber_masks_oauth_form_fields() -> None:
    scrubber = EventScrubber(
        denylist=[*DEFAULT_DENYLIST, *SENTRY_EXTRA_DENYLIST], send_default_pii=True
    )
    event: Any = {
        "request": {
            "data": {"client_secret": "cs", "refresh_token": "rt", "grant_type": "x"}
        }
    }
    scrubber.scrub_event(event)
    data = event["request"]["data"]
    assert data["grant_type"] == "x"
    assert data["client_secret"] != "cs"
    assert data["refresh_token"] != "rt"


# a position of the nearby page, of its API or of "Near me", and the rounded
# one sent to Photon
_NEARBY_URL = "https://site.example/place/nearby?lat=48.857&lon=2.344"
_NEARBY_QUERY = "lat=48.857&lon=2.344&radius=2000"
_PHOTON_QUERY = "lat=48.86&lon=2.34&radius=1&limit=8"


def _no_position(value: Any) -> bool:
    text = str(value)
    return "48.8" not in text and "2.34" not in text


def test_position_left_out_of_an_error_event() -> None:
    event = {"request": {"url": _NEARBY_URL, "query_string": _NEARBY_QUERY}}
    sent = _send(event)
    assert sent["request"]["url"] == "https://site.example/place/nearby"
    assert _no_position(sent)


def test_position_left_out_of_a_transaction() -> None:
    event = {
        "type": "transaction",
        "transaction": "/api/place/nearby",
        "request": {
            "url": "https://site.example/api/place/nearby?lat=48.857&lon=2.344",
            "query_string": _NEARBY_QUERY,
        },
        "spans": [
            {
                "op": "http.client",
                "data": {
                    "url": "https://photon.example/reverse",
                    "http.query": _PHOTON_QUERY,
                },
            }
        ],
    }
    sent = _send(event)
    assert sent["spans"][0]["data"]["http.query"] == ""
    assert _no_position(sent)


def test_position_left_out_of_page_headers() -> None:
    event = {
        "request": {
            "url": "https://site.example/place/abc",
            "headers": {
                "Referer": _NEARBY_URL,
                "HX-Current-URL": _NEARBY_URL + "&radius=500",
                "Accept": "text/html",
            },
        }
    }
    headers = _send(event)["request"]["headers"]
    assert headers == {
        "Referer": "https://site.example/place/nearby",
        "HX-Current-URL": "https://site.example/place/nearby",
        "Accept": "text/html",
    }
    other = {"request": {"headers": {"Referer": "https://site.example/s?q=x"}}}
    assert _send(other)["request"]["headers"]["Referer"].endswith("?q=x")


def test_position_left_out_of_posted_data() -> None:
    scrubber = EventScrubber(
        denylist=[*DEFAULT_DENYLIST, *SENTRY_EXTRA_DENYLIST], send_default_pii=True
    )
    event: Any = {"request": {"data": {"lat": "48.857", "lon": "2.344", "q": "x"}}}
    scrubber.scrub_event(event)
    assert event["request"]["data"]["q"] == "x"
    assert _no_position(event)


def test_position_left_out_of_a_breadcrumb() -> None:
    crumb = {
        "data": {"url": "https://photon.example/reverse", "http.query": _PHOTON_QUERY}
    }
    assert before_breadcrumb(crumb, {})["data"]["http.query"] == ""
    crumb = {"data": {"url": "https://photon.example/reverse?" + _PHOTON_QUERY}}
    assert before_breadcrumb(crumb, {})["data"]["url"] == (
        "https://photon.example/reverse"
    )
    crumb = {"data": {"url": "https://a.example/", "http.query": "flat=1&long=2"}}
    assert before_breadcrumb(crumb, {})["data"]["http.query"] == "flat=1&long=2"


def test_before_send_redacts_calendar_token() -> None:
    event = {
        "transaction": "/calendar/s3cr3t-T0ken_x.ics",
        "request": {"url": "https://site.example/calendar/s3cr3t-T0ken_x.ics"},
    }
    sent = _send(event)
    assert sent["request"]["url"] == "https://site.example/calendar/[Filtered].ics"
    assert sent["transaction"] == "/calendar/[Filtered].ics"
    assert "s3cr3t" not in str(sent)
    other = {"request": {"url": "https://site.example/event/abc.ics"}}
    assert _send(other)["request"]["url"] == "https://site.example/event/abc.ics"
