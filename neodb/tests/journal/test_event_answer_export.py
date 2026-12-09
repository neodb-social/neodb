import json
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from django.urls import reverse
from django.utils import timezone

from journal.exporters import NdjsonExporter
from journal.importers import NdjsonImporter
from journal.models import Event
from takahe.models import PostInteraction
from takahe.utils import Takahe
from tests.journal.test_event_notify import _peer_event
from tests.journal.test_my_events import _client
from tests.journal.test_shelf_federation import _make_remote_identity
from users.models import Preference, User


@pytest.mark.django_db(databases="__all__")
class TestEventAnswerExport:
    @pytest.fixture(autouse=True)
    def setup_data(self, tmp_path: Path, settings: Any) -> None:
        settings.MEDIA_ROOT = str(tmp_path)
        self.host = User.register(email="axhost@test.com", username="axhost")
        self.member = User.register(email="axmem@test.com", username="axmem")
        self.remote = _make_remote_identity("axremote")
        now = timezone.now()
        self.open = self._event("Open", now + timedelta(days=2))
        self.followers = self._event("Followers", now + timedelta(days=3), visibility=1)
        self.past = self._event("Past", now - timedelta(days=3))
        self.cancelled = self._event("Cancelled", now + timedelta(days=4))
        self.second = self._event("Second", now + timedelta(days=5))
        self.over = self._event("Over", now - timedelta(days=2))
        self.peer = _peer_event(self.remote, 51)
        Takahe.follow(self.member.identity.pk, self.host.identity.pk, True)
        me = self.member.identity.pk
        Takahe.set_rsvp(self.open.latest_post_id or 0, me, "going")
        Takahe.set_rsvp(self.followers.latest_post_id or 0, me, "maybe")
        Takahe.set_rsvp(self.past.latest_post_id or 0, me, "declined")
        Takahe.set_rsvp(self.cancelled.latest_post_id or 0, me, "going")
        Takahe.set_rsvp(self.second.latest_post_id or 0, me, "going")
        Takahe.set_rsvp(self.over.latest_post_id or 0, me, "going")
        Takahe.set_rsvp(self.peer.pk, me, "going")
        self.cancelled.cancel()

    def _event(self, title: str, start: datetime, **kwargs: Any) -> Event:
        return Event.update_local_event(
            self.host.identity, title=title, start_time=start, timezone="UTC", **kwargs
        )

    def _answers(self) -> dict[int, str]:
        return dict(
            PostInteraction.objects.filter(
                identity_id=self.member.identity.pk,
                type="rsvp",
                state__in=["new", "fanned_out"],
            ).values_list("post_id", "value")
        )

    def test_round_trip(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _client(self.member).post(reverse("journal:calendar_link"))
        token = Preference.objects.get(user=self.member).calendar_token
        assert token
        exporter = NdjsonExporter.create(user=self.member)
        exporter.run()
        with zipfile.ZipFile(exporter.local_path()) as zf:
            journal = zf.read("journal.ndjson").decode()
            assert all(token not in zf.read(n).decode() for n in zf.namelist())
        records = [
            r
            for r in (json.loads(line) for line in journal.splitlines()[1:])
            if r.get("type") == "EventAnswer"
        ]
        by_event = {r["event"]: r["answer"] for r in records}
        assert by_event == {
            self.open.latest_post.object_uri: "going",  # pyrefly: ignore[missing-attribute]
            self.followers.latest_post.object_uri: "maybe",  # pyrefly: ignore[missing-attribute]
            self.past.latest_post.object_uri: "declined",  # pyrefly: ignore[missing-attribute]
            self.cancelled.latest_post.object_uri: "going",  # pyrefly: ignore[missing-attribute]
            self.second.latest_post.object_uri: "going",  # pyrefly: ignore[missing-attribute]
            self.over.latest_post.object_uri: "going",  # pyrefly: ignore[missing-attribute]
            self.peer.object_uri: "going",
        }
        assert all(r["published"] for r in records)
        before = self._answers()
        for post_id in before:
            Takahe.set_rsvp(post_id, self.member.identity.pk, None)
        # one answer stays, and is not replaced
        Takahe.set_rsvp(self.open.latest_post_id or 0, self.member.identity.pk, "maybe")
        # an event no longer seen is skipped
        Takahe.unfollow(self.member.identity.pk, self.host.identity.pk)
        unknown = {
            "type": "EventAnswer",
            "event": "https://unknown.example/events/1",
            "answer": "going",
        }

        def no_fetch(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("no fetch")

        monkeypatch.setattr(httpx.Client, "send", no_fetch)
        path = tmp_path / "answers.zip"
        with (
            zipfile.ZipFile(exporter.local_path()) as zf,
            zipfile.ZipFile(path, "w") as out,
        ):
            for name in zf.namelist():
                data = zf.read(name)
                if name == "journal.ndjson":
                    data = (journal + json.dumps(unknown) + "\n").encode()
                out.writestr(name, data)
        importer = NdjsonImporter.create(user=self.member, file=str(path), visibility=0)
        importer.run()
        assert importer.metadata["failed"] == 0
        # only a going or maybe to an event here that is not over comes back:
        # not a not going, nor one to a peer's event, which would be sent
        after = self._answers()
        assert after == {
            self.open.latest_post_id: "maybe",
            self.second.latest_post_id: "going",
        }
