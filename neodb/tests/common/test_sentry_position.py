"""A position sent to the nearby views stays out of what Sentry gets, with
the real SDK, a real request and a transport that keeps the envelopes."""

import json
from typing import Any

import pytest
import sentry_sdk
from django.test import Client
from django.urls import reverse
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.transport import Transport

from catalog.models import Place
from common.sentry import sentry_options
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")

LAT, LON = "-33.86785", "151.20732"
# digits of the position, and of values made from it
DIGITS = ("33.867", "33.868", "151.207")
NEARBY_FUNCTIONS = {
    ("catalog.views.place", "place_nearby_results"),
    ("catalog.views.place", "_nearby"),
    ("catalog.models.place", "nearby"),
    ("catalog.models.place", "nearby_queryset"),
    ("catalog.apis", "nearby_places"),
    ("journal.views.checkin", "place_near"),
}


class _Keep(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.envelopes: list[Envelope] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.envelopes.append(envelope)


@pytest.fixture
def sent():
    transport = _Keep()
    sentry_sdk.init(
        dsn="https://key@sentry.example/1",
        transport=transport,
        integrations=[DjangoIntegration()],
        default_integrations=True,
        enable_logs=True,
        traces_sample_rate=1.0,
        **sentry_options(),
    )
    yield transport
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


def _items(transport: _Keep, kind: str) -> list[Any]:
    sentry_sdk.get_client().flush()
    return [
        json.loads(item.get_bytes())
        for envelope in transport.envelopes
        for item in envelope.items
        if item.type == kind
    ]


def _text(transport: _Keep) -> str:
    sentry_sdk.get_client().flush()
    return b"".join(e.serialize() for e in transport.envelopes).decode()


def _driver(latitude: float, longitude: float) -> None:
    raise ValueError("driver failed")


# a chained error, as a database error wraps the error of its driver, whose
# own stack starts below the nearby frames
def _boom(latitude: float, longitude: float) -> None:
    try:
        _driver(latitude, longitude)
    except ValueError as e:
        raise RuntimeError("no distance") from e


def _frames(event: dict) -> list[dict]:
    return [
        frame
        for value in event["exception"]["values"]
        for frame in (value.get("stacktrace") or {}).get("frames", [])
    ]


@pytest.mark.parametrize("view", ["page", "api", "picker"])
def test_error_in_a_nearby_view(sent, monkeypatch, view):
    Place.objects.create(
        localized_title=[{"lang": "en", "text": "Opera"}],
        latitude=float(LAT),
        longitude=float(LON),
    )
    monkeypatch.setattr("catalog.models.place.distance_expression", _boom)
    client = Client(raise_request_exception=False)
    position = {"lat": LAT, "lon": LON}
    if view == "api":
        r = client.get("/api/place/nearby", position)
    elif view == "page":
        r = client.post(reverse("catalog:place_nearby_results"), position)
    else:
        user = User.register(email="sentrynear@example.com", username="sentrynear")
        client.force_login(user, backend="mastodon.auth.OAuth2Backend")
        r = client.post(reverse("journal:place_near"), position)
    assert r.status_code == 500
    events = _items(sent, "event")
    assert len(events) == 1
    stacks = [
        (v.get("stacktrace") or {}).get("frames", [])
        for v in events[0]["exception"]["values"]
    ]
    assert len(stacks) == 2
    frames = _frames(events[0])
    named = {(f.get("module"), f.get("function")): f for f in frames}
    nearby = [named[k] for k in NEARBY_FUNCTIONS if k in named]
    assert len(nearby) == {"api": 2, "page": 4, "picker": 3}[view]
    assert all("vars" not in f for f in nearby)
    assert all("vars" not in f for f in frames if f.get("function") == "_driver")
    # the frames outside still have their variables, so they were collected
    assert any("vars" in f for f in frames)
    text = _text(sent)
    for digits in DIGITS:
        assert digits not in text, digits


def test_bad_request_log(sent):
    r = Client().get("/api/place/nearby", {"lat": LAT, "lon": "999"})
    assert r.status_code == 400
    logs = [log for item in _items(sent, "log") for log in item.get("items", [item])]
    request_logs = [
        log
        for log in logs
        if (log.get("attributes") or {}).get("logger.name", {}).get("value")
        == "django.request"
    ]
    assert request_logs, logs
    attributes = request_logs[0]["attributes"]
    assert "[Filtered]" in attributes["request"]["value"]
    text = _text(sent)
    for digits in DIGITS:
        assert digits not in text, digits
