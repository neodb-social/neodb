import datetime

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from lxml import html

from common.models import SiteConfig
from journal.importers import AnchorImporter, SwarmImporter
from mastodon.models.bluesky import BlueskyAccount
from tests.journal.checkin_import_data import DID, swarm_checkin, swarm_file, swarm_zip
from users.models import Task, User

pytestmark = pytest.mark.django_db(databases="__all__")


@pytest.fixture(autouse=True)
def _no_queue(monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig, "system", SiteConfig.system.model_copy(deep=True))
    enqueued: list[Task] = []
    monkeypatch.setattr(Task, "enqueue", lambda self: enqueued.append(self))
    return enqueued


@pytest.fixture
def user() -> User:
    return User.register(email="checkin-views@example.com", username="checkinviews")


@pytest.fixture
def client(user) -> Client:
    c = Client()
    c.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return c


def _link(user: User) -> None:
    BlueskyAccount.objects.create(
        user=user, uid=DID, domain="-", handle="views.example.com"
    )


def _checked(content: str) -> list[str]:
    doc = html.fromstring(content)
    return [i.get("id") for i in doc.xpath('//input[@name="visibility"][@checked]')]


def _upload(content: bytes, name: str = "export.zip") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, content, content_type="application/zip")


def test_anchor_tile_only_with_a_linked_account(client, user):
    content = client.get(reverse("users:data")).content.decode()
    assert reverse("users:import_swarm") in content
    assert reverse("users:import_anchor") not in content
    _link(user)
    content = client.get(reverse("users:data")).content.decode()
    assert reverse("users:import_anchor") in content
    assert "Anchor has closed; this reads the check-ins that remain" in content


def test_anchor_page_without_account_has_no_form(client):
    response = client.get(reverse("users:import_anchor"))
    assert response.status_code == 200
    content = response.content.decode()
    assert "Link your ATProto account" in content
    assert 'name="visibility"' not in content


def test_anchor_page_with_account(client, user):
    _link(user)
    content = client.get(reverse("users:import_anchor")).content.decode()
    assert "@views.example.com" in content
    assert "Anchor has closed; this reads the check-ins that remain" in content
    assert "rounded to 3 decimals" in content
    assert _checked(content) == ["v_visibility_2"]


def test_swarm_page_defaults_to_mentioned_only(client):
    content = client.get(reverse("users:import_swarm")).content.decode()
    assert _checked(content) == ["v_visibility_2"]
    assert "rounded to 2 decimals" in content


def test_swarm_page_without_place_search(client):
    SiteConfig.system.photon_url = ""
    content = client.get(reverse("users:import_swarm")).content.decode()
    assert "does not search OpenStreetMap" in content


def test_other_forms_still_default_to_public(client, monkeypatch):
    monkeypatch.setattr(SiteConfig.system, "enable_import_twitter", True)
    content = client.get(reverse("users:import_twitter")).content.decode()
    assert _checked(content) == ["v_visibility_0"]


def test_swarm_upload(client, user, _no_queue):
    zipped = swarm_zip({"checkins1.json": swarm_file([swarm_checkin()])})
    response = client.post(reverse("users:import_swarm"), {"file": _upload(zipped)})
    assert response.status_code == 302
    assert response["Location"] == reverse("users:import_swarm")
    task = SwarmImporter.latest_task(user)
    assert task is not None
    assert task.metadata["visibility"] == 2
    assert task.metadata["file"]
    assert _no_queue == [task]
    # the page the form swaps its section from has the status and cancel
    page = html.fromstring(client.get(response["Location"]).content)
    (section,) = page.xpath('//*[@id="checkin-import"]')
    assert section.xpath(".//*[contains(@class, 'task-status')]")
    assert section.xpath(f'.//form[@action="{reverse("users:import_swarm_cancel")}"]')
    assert not section.xpath('.//input[@type="file"]')


@pytest.mark.parametrize("running", [SwarmImporter, AnchorImporter])
def test_second_checkin_import_refused(client, user, running, tmp_path):
    _link(user)
    if running is SwarmImporter:
        running.create(user, visibility=2, file=str(tmp_path / "a.zip"))
    else:
        running.create(user, visibility=2, did=DID)
    zipped = swarm_zip({"checkins1.json": swarm_file([swarm_checkin()])})
    response = client.post(reverse("users:import_swarm"), {"file": _upload(zipped)})
    assert response.status_code == 400
    response = client.post(reverse("users:import_anchor"), {"visibility": "2"})
    assert response.status_code == 400
    assert Task.objects.filter(user=user).count() == 1
    for name in ("users:import_swarm", "users:import_anchor"):
        page = client.get(reverse(name)).content.decode()
        assert 'name="visibility"' not in page
    other = "users:import_anchor" if running is SwarmImporter else "users:import_swarm"
    assert (
        "An import of check-ins is running"
        in client.get(reverse(other)).content.decode()
    )


def test_stale_checkin_import_does_not_block(client, user, tmp_path):
    task = SwarmImporter.create(user, visibility=2, file=str(tmp_path / "a.zip"))
    Task.objects.filter(pk=task.pk).update(
        state=Task.States.started,
        edited_time=timezone.now() - datetime.timedelta(hours=2),
    )
    zipped = swarm_zip({"checkins1.json": swarm_file([swarm_checkin()])})
    response = client.post(reverse("users:import_swarm"), {"file": _upload(zipped)})
    assert response.status_code == 302
    assert SwarmImporter.objects.filter(user=user).count() == 2


def test_swarm_upload_of_one_file(client, user):
    response = client.post(
        reverse("users:import_swarm"),
        {
            "file": _upload(swarm_file([swarm_checkin()]), "checkins1.json"),
            "visibility": "0",
        },
    )
    assert response.status_code == 302
    task = SwarmImporter.latest_task(user)
    assert task and task.metadata["visibility"] == 0
    assert task.metadata["file"].endswith(".json")


@pytest.mark.parametrize(
    "content",
    [b"not an export", swarm_zip({}), b""],
    ids=["text", "zip-without-checkins", "empty"],
)
def test_swarm_upload_refused(client, user, content):
    response = client.post(reverse("users:import_swarm"), {"file": _upload(content)})
    assert response.status_code == 400
    assert SwarmImporter.latest_task(user) is None


def test_swarm_without_file(client, user):
    assert client.post(reverse("users:import_swarm"), {}).status_code == 400


@pytest.mark.parametrize("visibility", ["7", "x", "-1"])
def test_bad_visibility(client, user, visibility):
    zipped = swarm_zip({"checkins1.json": swarm_file([swarm_checkin()])})
    response = client.post(
        reverse("users:import_swarm"),
        {"file": _upload(zipped), "visibility": visibility},
    )
    assert response.status_code == 400
    assert SwarmImporter.latest_task(user) is None


def test_anchor_import_uses_the_linked_did(client, user, _no_queue):
    _link(user)
    response = client.post(
        reverse("users:import_anchor"), {"visibility": "1", "did": "did:plc:other"}
    )
    assert response.status_code == 302
    assert response["Location"] == reverse("users:import_anchor")
    task = AnchorImporter.latest_task(user)
    assert task is not None
    assert task.metadata["did"] == DID
    assert task.metadata["visibility"] == 1
    assert _no_queue == [task]


def test_anchor_import_without_account(client, user):
    response = client.post(reverse("users:import_anchor"), {"visibility": "2"})
    assert response.status_code == 400
    assert AnchorImporter.latest_task(user) is None


@pytest.mark.parametrize("url_name", ["users:import_swarm", "users:import_anchor"])
def test_login_required(url_name):
    response = Client().post(reverse(url_name), {})
    assert response.status_code == 302
    assert "/login" in response["Location"]


def test_cancel_a_pending_import(client, user, tmp_path):
    path = tmp_path / "export.zip"
    path.write_bytes(b"zip")
    task = SwarmImporter.create(user, visibility=2, file=str(path))
    response = client.post(reverse("users:import_swarm_cancel"))
    assert response.status_code == 302
    task.refresh_from_db()
    assert task.state == Task.States.failed
    assert task.metadata["phase"] == "cancelled"
    assert not path.exists()


def test_cancel_a_running_import_keeps_its_upload(client, user, tmp_path):
    path = tmp_path / "export.zip"
    path.write_bytes(b"zip")
    task = SwarmImporter.create(user, visibility=2, file=str(path))
    Task.objects.filter(pk=task.pk).update(state=Task.States.started)
    client.post(reverse("users:import_swarm_cancel"))
    task.refresh_from_db()
    assert task.metadata["phase"] == "cancelled"
    # the worker drops it when it stops
    assert path.exists()


def test_cancel_leaves_a_finished_import(client, user):
    task = AnchorImporter.create(user, visibility=2, did=DID)
    Task.objects.filter(pk=task.pk).update(state=Task.States.complete)
    client.post(reverse("users:import_anchor_cancel"))
    task.refresh_from_db()
    assert task.state == Task.States.complete


def test_cancel_needs_post(client):
    assert client.get(reverse("users:import_swarm_cancel")).status_code == 405


def test_status_lists_places_not_found(client, user):
    task = SwarmImporter.create(user, visibility=2)
    task.metadata["unresolved_items"] = [
        "Lost Diner | 2018-02-03 | https://foursquare.com/v/lost | place not found"
    ]
    Task.objects.filter(pk=task.pk).update(
        metadata=task.metadata, state=Task.States.complete
    )
    response = client.get(
        reverse("users:user_task_status", args=["journal.swarmimporter"])
    )
    # the poll of an ended import swaps the form back in
    assert response["HX-Retarget"] == "#checkin-import"
    assert response["HX-Reselect"] == "#checkin-import"
    content = response.content.decode()
    assert "Places not found" in content
    assert "Lost Diner | 2018-02-03 | https://foursquare.com/v/lost" in content
    assert 'type="file"' in content
    page = client.get(reverse("users:import_swarm")).content.decode()
    assert "Lost Diner" in page
    assert reverse("users:import_swarm_cancel") not in page


def test_running_import_shows_cancel(client, user):
    SwarmImporter.create(user, visibility=2)
    page = client.get(reverse("users:import_swarm")).content.decode()
    assert reverse("users:import_swarm_cancel") in page
    assert 'type="file"' not in page
    response = client.get(
        reverse("users:user_task_status", args=["journal.swarmimporter"])
    )
    assert "HX-Retarget" not in response
