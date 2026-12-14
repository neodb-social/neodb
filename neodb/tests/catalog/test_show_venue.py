import json

import pytest
from django.db import connection
from django.test import Client

from catalog.forms import CatalogForms
from catalog.models import (
    Edition,
    ExternalResource,
    IdType,
    Performance,
    PerformanceProduction,
    Place,
)


def _place(title: str, **kwargs) -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _show(title: str, **kwargs) -> Performance:
    return Performance.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _production(title: str, **kwargs) -> PerformanceProduction:
    return PerformanceProduction.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _production_form_data(**kwargs) -> dict:
    data = {
        "localized_title": json.dumps([{"lang": "en", "text": "Run"}]),
        "localized_description": "[]",
        "orig_title": "",
        "opening_date": "2024-05",
        "closing_date": "",
        "troupe": "[]",
        "location": "[]",
        "director": "[]",
        "playwright": "[]",
        "orig_creator": "[]",
        "composer": "[]",
        "choreographer": "[]",
        "actor": "[]",
        "performer": "[]",
        "crew": "[]",
        "official_site": "",
        "venue": "",
        "primary_lookup_id_type": "",
        "primary_lookup_id_value": "",
    }
    data.update(kwargs)
    return data


@pytest.mark.django_db(databases="__all__")
class TestShowVenue:
    def test_place_merge_and_recast(self):
        globe = _place("Globe")
        target = _place("Shakespeare's Globe")
        show = _show("Hamlet", venue=globe)
        run = _production("2024", show=show, venue=globe)
        globe.merge_to(target)
        assert Performance.objects.get(pk=show.pk).venue_id == target.pk
        assert PerformanceProduction.objects.get(pk=run.pk).venue_id == target.pk
        target.recast_to(Edition)
        # the deferred foreign key of a dangling venue would fail here
        connection.check_constraints()
        show = Performance.objects.get(pk=show.pk)
        assert show.venue_id is None
        assert show.location == ["Shakespeare's Globe"]
        run = PerformanceProduction.objects.get(pk=run.pk)
        assert run.venue_id is None
        assert run.location == ["Shakespeare's Globe"]

    def test_recast_keeps_location_text(self):
        globe = _place("Globe")
        run = _production("2024", venue=globe, location=["Bankside"])
        globe.recast_to(Edition)
        assert PerformanceProduction.objects.get(pk=run.pk).location == ["Bankside"]

    def test_merge_keeps_venue(self):
        globe = _place("Globe")
        show = _show("Hamlet", venue=globe)
        target = _show("Hamlet (Globe)")
        show.merge_to(target)
        assert Performance.objects.get(pk=target.pk).venue_id == globe.pk
        run = _production("2024", venue=globe)
        run_target = _production("2024 run")
        run.merge_to(run_target)
        assert PerformanceProduction.objects.get(pk=run_target.pk).venue_id == globe.pk

    def test_api_has_venue_reference(self):
        globe = _place("Globe")
        show = _show("Hamlet", venue=globe)
        run = _production("2024", show=show, venue=globe)
        data = Client().get(f"/api/performance/{show.uuid}").json()
        assert data["venue"]["uuid"] == globe.uuid
        assert data["venue"]["title"] == "Globe"
        data = Client().get(f"/api/performance/production/{run.uuid}").json()
        assert data["venue"]["uuid"] == globe.uuid
        other = _show("Macbeth")
        assert Client().get(f"/api/performance/{other.uuid}").json()["venue"] is None

    def test_schema_org_location(self):
        globe = _place(
            "Globe",
            address={"street": "21 New Globe Walk", "locality": "London"},
        )
        run = _production("2024", location=["Old text"], venue=globe)
        location = run.to_schema_org()["location"]
        assert location["@type"] == "PerformingArtsTheater"
        assert location["name"] == "Globe"
        assert location["url"] == globe.absolute_url
        assert location["address"] == "21 New Globe Walk, London"
        run = _production("2025", location=["Old text"])
        assert run.to_schema_org()["location"] == {
            "@type": "PerformingArtsTheater",
            "name": "Old text",
        }

    def test_adopt_from_peer(self):
        globe = _place("Globe")
        ExternalResource.objects.create(
            item=globe,
            id_type=IdType.OpenStreetMap,
            id_value="way/5",
            url="https://www.openstreetmap.org/way/5",
        )
        known = {
            "title": "Globe",
            "external_resources": [{"url": "https://www.openstreetmap.org/way/5"}],
        }
        res = ExternalResource(
            id_type=IdType.Fediverse,
            id_value="https://peer.example/performance/1",
            url="https://peer.example/performance/1",
            metadata={"venue": known},
        )
        show = _show("Hamlet")
        assert show.adopt_venue([res])
        assert show.venue == globe
        res.metadata = {"venue": {"title": "Unknown hall"}}
        run = _production("2024")
        assert run.adopt_venue([res])
        assert run.venue is None
        assert run.location == ["Unknown hall"]

    def test_form_keeps_location_text(self):
        globe = _place("Globe")
        run = _production("2024", location=["Globe Theatre"])
        form = CatalogForms["PerformanceProduction"](
            _production_form_data(
                venue=globe.absolute_url, location=json.dumps(["Globe Theatre"])
            ),
            instance=run,
        )
        assert form.is_valid(), form.errors
        fields = list(form.fields)
        assert fields.index("venue") == fields.index("location") - 1
        form.save()
        run = PerformanceProduction.objects.get(pk=run.pk)
        assert run.venue_id == globe.pk
        assert run.location == ["Globe Theatre"]
        assert run.opening_date == "2024-05"
        form = CatalogForms["Performance"](instance=_show("Hamlet", venue=globe))
        assert form.initial["venue"] == globe.absolute_url

    def test_production_page(self):
        globe = _place("Globe", address={"locality": "London", "country": "GB"})
        show = _show("Hamlet")
        run = _production("2024", show=show, venue=globe, location=["Globe Theatre"])
        html = Client().get(run.url).content.decode()
        assert f'href="{globe.url}"' in html
        assert "London, United Kingdom" in html
        assert html.index(f'href="{globe.url}"') < html.index("Globe Theatre")
