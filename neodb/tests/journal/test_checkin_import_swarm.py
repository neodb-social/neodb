import datetime
import io
import json
import zipfile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from journal.importers import swarm
from journal.importers.checkin import (
    PHONE_MAX_RADIUS_M,
    VENUE_MATCH_RADIUS_M,
    VENUE_SEARCH_RADIUS_M,
    CheckinSourceError,
)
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
    export = read_export(path)
    assert export.bad == 0 and export.no_venue == 0
    assert [v.ref for v in export.visits] == [
        "swarm:a0",
        "swarm:a1",
        "swarm:a2",
        "swarm:b1",
    ]


@pytest.mark.parametrize(
    "name", ["checkins1.json", "export/checkins1.json", "a/b/c/checkins1.json"]
)
def test_parts_at_any_depth_are_read(tmp_path, name):
    path = _write(tmp_path, swarm_zip({name: swarm_file([swarm_checkin()])}))
    assert len(read_export(path).visits) == 1


def test_other_files_are_not_read(tmp_path):
    path = _write(
        tmp_path,
        swarm_zip(
            {
                "checkins1.json": swarm_file([swarm_checkin()]),
                "__MACOSX/._checkins1.json": b"\x00\x05\x16\x07",
                "checkins1.csv": b"id,venue\n1,2\n",
                "pix/checkins2.json.jpg": b"not an image",
            }
        ),
    )
    assert len(read_export(path).visits) == 1


def test_single_file(tmp_path):
    path = _write(tmp_path, swarm_file([swarm_checkin(hacc=65)]), "checkins.json")
    export = read_export(path)
    assert export.bad == 0
    (visit,) = export.visits
    assert visit.ref == "swarm:5f0000000000000000000001"
    venue = visit.venue
    assert venue.key == venue.cache_key == "swarm:4b0000000000000000000001"
    assert venue.name == "Café Synthétique"
    assert (venue.latitude, venue.longitude) == (10.0001, 20.0001)
    assert venue.catalog_radius_m == 215
    assert venue.search_radius_m == PHONE_MAX_RADIUS_M
    assert venue.decimals == 2
    assert venue.link == "https://foursquare.com/v/4b0000000000000000000001"


def test_link_only_for_a_venue_page():
    visit = parse_checkin(
        swarm_checkin(venue={"id": "abc", "name": "N", "url": "https://example.com/v"})
    )
    assert visit and visit.venue.link == ""
    visit = parse_checkin(
        swarm_checkin(
            venue={"id": "abc", "name": "N", "url": "https://foursquare.com/v/x/other"}
        )
    )
    assert visit and visit.venue.link == ""
    visit = parse_checkin(
        swarm_checkin(
            venue={"id": "abc", "name": "N", "url": "https://foursquare.com/v/abc"}
        )
    )
    assert visit and visit.venue.link == "https://foursquare.com/v/abc"
    visit = parse_checkin(
        swarm_checkin(
            venue={"id": "a/b", "name": "N", "url": "https://foursquare.com/v/x/a/b"}
        )
    )
    assert visit and visit.venue.link == "" and visit.venue.cache_key is None


def test_file_with_bom_and_bare_list(tmp_path):
    raw = b"\xef\xbb\xbf" + json.dumps([swarm_checkin()]).encode()
    assert len(read_export(_write(tmp_path, raw, "checkins.json")).visits) == 1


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


def test_damaged_zip(tmp_path):
    content = swarm_file([swarm_checkin(checkin_id=str(i)) for i in range(20)])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("checkins1.json", content)
    raw = bytearray(buf.getvalue())
    at = raw.index(content[:40]) + 30
    raw[at] = (raw[at] + 1) % 256
    path = _write(tmp_path, bytes(raw))
    with pytest.raises(CheckinSourceError, match="cannot be read"):
        read_export(path)


def test_missing_fields(tmp_path):
    items = [
        swarm_checkin(checkin_id="ok"),
        swarm_checkin(checkin_id=""),
        swarm_checkin(checkin_id="no-time", created=None),
        swarm_checkin(checkin_id="bad-time", created="yesterday"),
        "not an object",
        swarm_checkin(checkin_id="no-venue", venue_id=None, name=None),
        swarm_checkin(checkin_id="null-venue", venue=None),
        swarm_checkin(checkin_id="no-point", lat=None, lng=None),
        swarm_checkin(checkin_id="shout", type="shout"),
        swarm_checkin(checkin_id="venueless", type="venueless"),
    ]
    export = read_export(_write(tmp_path, swarm_file(items), "checkins.json"))
    assert export.bad == 4
    assert export.no_venue == 4
    by_ref = {v.ref: v for v in export.visits}
    assert set(by_ref) == {"swarm:ok", "swarm:no-point"}
    assert by_ref["swarm:no-point"].venue.latitude is None


def test_name_without_what_a_database_cannot_store():
    visit = parse_checkin(swarm_checkin(name="Caf\x00é\ud800 \n Two"))
    assert visit and visit.venue.name == "Café Two"


def test_duplicate_ids_read_once(tmp_path):
    items = [swarm_checkin(), swarm_checkin()]
    export = read_export(_write(tmp_path, swarm_file(items), "checkins.json"))
    assert len(export.visits) == 1


def test_point_from_venue_location_and_zero_point():
    visit = parse_checkin(
        swarm_checkin(
            lat=None,
            lng=None,
            venue={"id": "v", "name": "N", "location": {"lat": 1.5, "lng": 2.5}},
        )
    )
    assert visit and (visit.venue.latitude, visit.venue.longitude) == (1.5, 2.5)
    assert visit.venue.catalog_radius_m == VENUE_MATCH_RADIUS_M
    assert visit.venue.search_radius_m == VENUE_SEARCH_RADIUS_M
    assert visit.venue.decimals == 3
    visit = parse_checkin(swarm_checkin(lat=0, lng=0))
    assert visit and visit.venue.latitude is None


def test_venue_without_id_is_its_own_venue():
    a = parse_checkin(swarm_checkin(checkin_id="a", venue_id=None, name="Chain"))
    b = parse_checkin(swarm_checkin(checkin_id="b", venue_id=None, name="Chain"))
    assert a and b and a.venue.key != b.venue.key
    assert a.venue.cache_key is None and a.venue.link == ""


def test_huge_file_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(swarm, "MAX_CHECKIN_FILE_SIZE", 100)
    items = [swarm_checkin(checkin_id=str(i)) for i in range(5)]
    path = _write(tmp_path, swarm_zip({"checkins1.json": swarm_file(items)}))
    with pytest.raises(CheckinSourceError, match="too large"):
        read_export(path)
    path = _write(tmp_path, swarm_file(items), "checkins.json")
    with pytest.raises(CheckinSourceError, match="too large"):
        read_export(path)


def test_huge_files_together_refused(tmp_path, monkeypatch):
    part = swarm_file([swarm_checkin(checkin_id=str(i)) for i in range(5)])
    monkeypatch.setattr(swarm, "MAX_CHECKIN_TOTAL_SIZE", len(part) + 10)
    path = _write(tmp_path, swarm_zip({"checkins1.json": part, "checkins2.json": part}))
    with pytest.raises(CheckinSourceError, match="too large"):
        read_export(path)


def test_too_many_checkins_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(swarm, "MAX_VISITS", 2)
    items = [swarm_checkin(checkin_id=str(i)) for i in range(3)]
    with pytest.raises(CheckinSourceError, match="more than 2"):
        read_export(_write(tmp_path, swarm_file(items), "checkins.json"))
    # counted over the files, after each one
    parts = {
        f"checkins{n}.json": swarm_file([swarm_checkin(checkin_id=f"{n}")])
        for n in (1, 2, 3)
    }
    with pytest.raises(CheckinSourceError, match="more than 2"):
        read_export(_write(tmp_path, swarm_zip(parts)))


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
    # no local time west of UTC for the first moment of year 1
    assert parse_time("0001-01-01 00:00:00", -300) is None
    assert parse_time("9999-12-31 23:59:59", 300) is None


@pytest.mark.parametrize(
    "visibility,private,expected",
    [
        ("public", None, 0),
        ("friends", None, 1),
        ("closeFriends", None, 2),
        ("private", None, 2),
        ("unknown", None, 2),
        ("", None, 2),
        (7, None, 2),
        (None, None, 0),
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


@pytest.mark.parametrize(
    "shout,text",
    [
        ("@@friend", "＠＠friend"),
        ("&#64;friend &#x40;b &#0064c &commat;d", "＠friend ＠b ＠c ＠d"),
        ("<span>@</span>friend", "<span>＠</span>friend"),
        ("x<i></i>@friend", "x<i></i>＠friend"),
        ("https://example.social/@friend", "https://example.social/@friend"),
    ],
)
def test_shout_has_no_at_the_mention_parser_reads(shout, text):
    visit = parse_checkin(swarm_checkin(shout=shout))
    assert visit and visit.text == text


def test_canonical_url_is_not_kept():
    visit = parse_checkin(
        swarm_checkin(canonicalUrl="https://www.swarmapp.com/c/secret")
    )
    assert visit and "secret" not in repr(visit)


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


def test_file_of_empty_objects_refused_before_parsing(tmp_path, monkeypatch):
    def no_parse(*args, **kwargs):
        raise AssertionError("parsed")

    monkeypatch.setattr(swarm.json, "loads", no_parse)
    bomb = b"[" + b"{}," * (swarm.MAX_OBJECTS_PER_FILE + 1) + b"{}]"
    assert len(bomb) < swarm.MAX_CHECKIN_FILE_SIZE
    with pytest.raises(CheckinSourceError, match="too many objects"):
        read_export(_write(tmp_path, bomb, "checkins.json"))
    with pytest.raises(CheckinSourceError, match="too many objects"):
        read_export(_write(tmp_path, swarm_zip({"checkins1.json": bomb})))


def test_long_history_in_one_file(tmp_path):
    items = [swarm_checkin(checkin_id=f"c{i}", shout="s" * 200) for i in range(20_000)]
    raw = swarm_file(items)
    assert 8 * 1024 * 1024 < len(raw) < swarm.MAX_CHECKIN_FILE_SIZE
    assert len(read_export(_write(tmp_path, raw, "checkins.json")).visits) == 20_000


def test_file_limits():
    assert swarm.MAX_CHECKIN_FILE_SIZE == 32 * 1024 * 1024
    assert swarm.MAX_OBJECTS_PER_FILE == 2_000_000
    assert swarm.MAX_CHECKIN_TOTAL_SIZE == 256 * 1024 * 1024
    assert swarm.MAX_VISITS == 100_000
