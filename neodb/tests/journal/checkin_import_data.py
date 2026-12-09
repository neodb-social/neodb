"""Made-up exports of Swarm and records of Anchor, in their shapes; no data
of a real person."""

import io
import json
import zipfile
from typing import Any

DID = "did:plc:testimporter00000000000000"
OTHER_DID = "did:plc:someoneelse00000000000000"


def swarm_checkin(
    checkin_id: str = "5f0000000000000000000001",
    created: Any = "2019-05-04 09:08:07.000000",
    offset: Any = 120,
    venue_id: str | None = "4b0000000000000000000001",
    name: str | None = "Café Synthétique",
    lat: float | None = 10.0001,
    lng: float | None = 20.0001,
    shout: str | None = None,
    visibility: str = "public",
    **extra: Any,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": checkin_id,
        "createdAt": created,
        "type": "checkin",
        "visibility": visibility,
        "entities": [],
        "timeZoneOffset": offset,
        "comments": {"count": 0},
    }
    venue: dict[str, Any] = {}
    if venue_id is not None:
        venue["id"] = venue_id
        venue["url"] = f"https://foursquare.com/v/venue/{venue_id}"
    if name is not None:
        venue["name"] = name
    if venue:
        item["venue"] = venue
    if lat is not None and lng is not None:
        item["lat"] = lat
        item["lng"] = lng
    if shout is not None:
        item["shout"] = shout
    item.update(extra)
    return item


def swarm_file(items: list[Any]) -> bytes:
    return json.dumps({"count": len(items), "items": items}).encode()


def swarm_zip(files: dict[str, bytes], others: bool = True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
        if others:
            zf.writestr("photos1.json", json.dumps({"count": 0, "items": []}))
            zf.writestr("venueRatings.json", "{}")
            zf.writestr("pix/1_abc.jpg", b"not an image")
    return buf.getvalue()


def anchor_record(
    rkey: str = "3kabc0000001",
    created: str = "2025-03-02T10:30:00Z",
    name: str = "Synthetic Bakery",
    lat: Any = "10.0001",
    lon: Any = "20.0001",
    text: str = "",
    fsq_id: str | None = None,
    did: str = DID,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "$type": "app.dropanchor.checkin",
        "text": text,
        "createdAt": created,
        "address": {"name": name, "locality": "Testville", "country": "XX"},
        "geo": {"latitude": lat, "longitude": lon},
    }
    if fsq_id:
        value["fsq"] = {"fsqPlaceId": fsq_id, "name": name}
    return {
        "uri": f"at://{did}/app.dropanchor.checkin/{rkey}",
        "cid": "bafyreitest",
        "value": value,
    }


def anchor_legacy_record(
    rkey: str = "3kabc0000002",
    address_rkey: str = "3kaddr000001",
    created: str = "2024-07-01T08:00:00.000Z",
    lat: Any = 10.0001,
    lon: Any = 20.0001,
    text: str = "",
    address_did: str = DID,
) -> dict[str, Any]:
    return {
        "uri": f"at://{DID}/app.dropanchor.checkin/{rkey}",
        "cid": "bafyreitest",
        "value": {
            "$type": "app.dropanchor.checkin",
            "text": text,
            "createdAt": created,
            "addressRef": {
                "uri": f"at://{address_did}/community.lexicon.location.address/{address_rkey}",
                "cid": "bafyreiaddr",
            },
            "coordinates": {"latitude": lat, "longitude": lon},
            "category": "cafe",
        },
    }


def anchor_address(
    rkey: str = "3kaddr000001", name: str = "Synthetic Bakery", did: str = DID
) -> dict[str, Any]:
    return {
        "uri": f"at://{did}/community.lexicon.location.address/{rkey}",
        "cid": "bafyreiaddr",
        "value": {
            "$type": "community.lexicon.location.address",
            "name": name,
            "locality": "Testville",
        },
    }
