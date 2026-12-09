import datetime
import io
import json
import zipfile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from journal.importers import swarm
from journal.importers.checkin import CheckinSourceError
from journal.importers.swarm import (
    SwarmImporter,
    checkin_members,
    parse_checkin,
    parse_time,
    read_export,
)
from tests.journal.checkin_import_data import (
    swarm_checkin,
    swarm_file,
    swarm_zip,
)


def _write(tmp_path, content: bytes, name: str = "export.zip") -> str:
    path = tmp_path / name
    path.write_bytes(content)
    return str(path)


def test_numbered_parts_in_a_zip(tmp_path):
    first = [swarm_checkin(checkin_id=f"a{i}") for i in range(3)]
    second = [swarm_checkin(checkin_id="b1")]
    path = _write(
        tmp_path,
        swarm_zip(
            {"checkins1.json": swarm_file(first), "checkins2.json": swarm_file(second)}
        ),
    )
    visits, bad = read_export(path)
    assert bad == 0
    assert [v.ref for v in visits] == ["swarm:a0", "swarm:a1", "swarm:a2", "swarm:b1"]


def test_parts_in_one_folder_are_read(tmp_path):
    path = _write(
        tmp_path,
        swarm_zip({"export/checkins1.json": swarm_file([swarm_checkin()])}),
    )
    visits, _bad = read_export(path)
    assert len(visits) == 1


def test_deeper_files_are_not_read(tmp_path):
    path = _write(
        tmp_path, swarm_zip({"a/b/checkins1.json": swarm_file([swarm_checkin()])})
    )
    with pytest.raises(CheckinSourceError):
        read_export(path)


def test_single_file(tmp_path):
    path = _write(tmp_path, swarm_file([swarm_checkin()]), "checkins.json")
    visits, bad = read_export(path)
    assert bad == 0
    assert len(visits) == 1
    visit = visits[0]
    assert visit.ref == "swarm:5f0000000000000000000001"
    assert visit.venue.key == "swarm:4b0000000000000000000001"
    assert visit.venue.name == "Café Synthétique"
    assert (visit.venue.latitude, visit.venue.longitude) == (10.0001, 20.0001)


def test_file_with_bom_and_bare_list(tmp_path):
    raw = b"\xef\xbb\xbf" + json.dumps([swarm_checkin()]).encode()
    visits, _bad = read_export(_write(tmp_path, raw, "checkins.json"))
    assert len(visits) == 1


def test_bad_json(tmp_path):
    path = _write(tmp_path, swarm_zip({"checkins1.json": b"{not json"}))
    with pytest.raises(CheckinSourceError, match="checkins1.json is not valid JSON"):
        read_export(path)


def test_not_a_list(tmp_path):
    path = _write(tmp_path, b'{"items": {"a": 1}}', "checkins.json")
    with pytest.raises(CheckinSourceError, match="not a list"):
        read_export(path)


def test_zip_without_checkins(tmp_path):
    path = _write(tmp_path, swarm_zip({}))
    with pytest.raises(CheckinSourceError, match="no check-in files"):
        read_export(path)


def test_missing_fields(tmp_path):
    items = [
        swarm_checkin(checkin_id="ok"),
        swarm_checkin(checkin_id=""),
        swarm_checkin(checkin_id="no-time", created=None),
        swarm_checkin(checkin_id="bad-time", created="yesterday"),
        "not an object",
        swarm_checkin(checkin_id="no-venue", venue_id=None, name=None),
        swarm_checkin(checkin_id="no-point", lat=None, lng=None),
        swarm_checkin(checkin_id="shout", type="shout"),
    ]
    visits, bad = read_export(_write(tmp_path, swarm_file(items), "checkins.json"))
    assert bad == 4
    by_ref = {v.ref: v for v in visits}
    assert set(by_ref) == {"swarm:ok", "swarm:no-venue", "swarm:no-point"}
    assert by_ref["swarm:no-venue"].venue.name == ""
    assert by_ref["swarm:no-venue"].venue.key == "swarm-visit:no-venue"
    assert by_ref["swarm:no-point"].venue.latitude is None


def test_duplicate_ids_read_once(tmp_path):
    items = [swarm_checkin(), swarm_checkin()]
    visits, _bad = read_export(_write(tmp_path, swarm_file(items), "checkins.json"))
    assert len(visits) == 1


def test_point_from_venue_location_and_zero_point():
    visit = parse_checkin(
        swarm_checkin(
            lat=None,
            lng=None,
            venue={"id": "v", "name": "N", "location": {"lat": 1.5, "lng": 2.5}},
        )
    )
    assert visit and (visit.venue.latitude, visit.venue.longitude) == (1.5, 2.5)
    visit = parse_checkin(swarm_checkin(lat=0, lng=0))
    assert visit and visit.venue.latitude is None


def test_chain_without_venue_id_keyed_by_area():
    a = parse_checkin(swarm_checkin(checkin_id="a", venue_id=None, name="Chain"))
    b = parse_checkin(
        swarm_checkin(checkin_id="b", venue_id=None, name="Chain", lat=30.0, lng=40.0)
    )
    assert a and b and a.venue.key != b.venue.key


def test_huge_file_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(swarm, "MAX_CHECKIN_FILE_SIZE", 100)
    items = [swarm_checkin(checkin_id=str(i)) for i in range(5)]
    path = _write(tmp_path, swarm_zip({"checkins1.json": swarm_file(items)}))
    with pytest.raises(CheckinSourceError, match="too large"):
        read_export(path)
    path = _write(tmp_path, swarm_file(items), "checkins.json")
    with pytest.raises(CheckinSourceError, match="too large"):
        read_export(path)


def test_too_many_checkins_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(swarm, "MAX_VISITS", 2)
    items = [swarm_checkin(checkin_id=str(i)) for i in range(3)]
    with pytest.raises(CheckinSourceError, match="more than 2"):
        read_export(_write(tmp_path, swarm_file(items), "checkins.json"))


def test_too_many_members_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(swarm, "MAX_ZIP_MEMBERS", 2)
    path = _write(tmp_path, swarm_zip({"checkins1.json": swarm_file([])}))
    with pytest.raises(CheckinSourceError, match="too many files"):
        read_export(path)


@pytest.mark.parametrize(
    "name",
    [
        "../checkins1.json",
        "/etc/checkins1.json",
        "a/../../checkins1.json",
        "..\\checkins1.json",
        "C:/checkins1.json",
        "pix/../../evil.jpg",
    ],
)
def test_path_tricks_refused(tmp_path, name):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("checkins1.json", swarm_file([swarm_checkin()]))
        zf.writestr(name, b"{}")
    path = _write(tmp_path, buf.getvalue())
    with pytest.raises(CheckinSourceError, match="outside"):
        read_export(path)
    with zipfile.ZipFile(path) as zf:
        with pytest.raises(CheckinSourceError):
            checkin_members(zf)


@pytest.mark.parametrize(
    "created,offset,utc,local_hour",
    [
        ("2019-05-04 09:08:07.000000", 120, "2019-05-04T09:08:07+00:00", 11),
        ("2019-05-04 09:08:07", -300, "2019-05-04T09:08:07+00:00", 4),
        ("2019-05-04T09:08:07Z", 0, "2019-05-04T09:08:07+00:00", 9),
        (1556960887, 480, "2019-05-04T09:08:07+00:00", 17),
        ("2019-05-04 09:08:07", None, "2019-05-04T09:08:07+00:00", 9),
        ("2019-05-04 09:08:07", 100000, "2019-05-04T09:08:07+00:00", 9),
    ],
)
def test_time_zones(created, offset, utc, local_hour):
    dt = parse_time(created, offset)
    assert dt is not None
    assert dt.astimezone(datetime.UTC).isoformat() == utc
    assert dt.hour == local_hour


def test_bad_times():
    assert parse_time(None, 0) is None
    assert parse_time("", 0) is None
    assert parse_time("2019-13-45 99:00:00", 0) is None
    assert parse_time(True, 0) is None
    assert parse_time(1e20, 0) is None


@pytest.mark.parametrize(
    "visibility,private,expected",
    [
        ("public", None, 0),
        ("friends", None, 1),
        ("closeFriends", None, 2),
        ("private", None, 2),
        ("unknown", None, 0),
        ("public", True, 2),
    ],
)
def test_visibility_of_source(visibility, private, expected):
    extra = {"private": private} if private is not None else {}
    visit = parse_checkin(swarm_checkin(visibility=visibility, **extra))
    assert visit and visit.visibility == expected


def test_shout_is_plain_text_without_mentions():
    visit = parse_checkin(
        swarm_checkin(shout="  <b>Hi</b> with @friend and mail@example.com\x07 ")
    )
    assert visit and visit.text == "<b>Hi</b> with ＠friend and mail@example.com"


def test_validate_file():
    good_zip = swarm_zip({"checkins1.json": swarm_file([swarm_checkin()])})
    assert SwarmImporter.validate_file(SimpleUploadedFile("a.zip", good_zip))
    assert SwarmImporter.validate_file(
        SimpleUploadedFile("checkins1.json", swarm_file([swarm_checkin()]))
    )
    assert not SwarmImporter.validate_file(SimpleUploadedFile("a.zip", swarm_zip({})))
    assert not SwarmImporter.validate_file(SimpleUploadedFile("a.txt", b"hello"))
    assert not SwarmImporter.validate_file(None)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("checkins1.json", swarm_file([]))
        zf.writestr("../x", b"")
    assert not SwarmImporter.validate_file(SimpleUploadedFile("a.zip", buf.getvalue()))
