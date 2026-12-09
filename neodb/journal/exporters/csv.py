import csv
import os
import shutil
import tempfile

from django.conf import settings

from catalog.models import Edition, Item, ItemCategory
from common.storage import generate_media_key, media_file_writer
from journal.models import (
    Checkin,
    Event,
    Note,
    PiecePost,
    Review,
    ShelfMember,
    q_item_in_category,
)
from journal.models.checkin import MADE_BY_CHECKIN_KEY
from users.models import Task

#

_mark_heading = [
    "title",
    "info",
    "links",
    "timestamp",
    "status",
    "rating",
    "comment",
    "tags",
    "made_by_checkin",
]

_review_heading = [
    "title",
    "info",
    "links",
    "timestamp",
    "title",
    "content",
]

_note_heading = [
    "title",
    "info",
    "links",
    "timestamp",
    "progress",
    "title",
    "content",
]

_checkin_heading = [
    "title",
    "info",
    "links",
    "timestamp",
    "content",
    "related_links",
    "source",
]

# times are instants in ISO 8601; the zone tells how the organizer reads them
_event_heading = [
    "title",
    "start_time",
    "end_time",
    "timezone",
    "all_day",
    "status",
    "place_title",
    "place_info",
    "place_links",
    "location_name",
    "address",
    "online_url",
    "related_links",
    "timestamp",
    "tags",
    "content",
]


class CsvExporter(Task):
    class Meta:
        app_label = "journal"  # workaround bug in TypedModel

    TaskQueue = "export"
    DefaultMetadata = {
        "file": None,
        "total": 0,
    }

    @property
    def filename(self) -> str:
        d = self.created_time.strftime("%Y%m%d%H%M%S")
        return f"neodb_{self.user.username}_{d}_csv"

    def get_item_info(self, item: Item) -> str:
        s = []
        for a in [
            "imdb",
            "isbn",
            "year",
            "pub_year",
            "season_number",
            "episode_number",
        ]:
            if hasattr(item, a) and getattr(item, a):
                s.append(f"{a}:{getattr(item, a)}")
        if isinstance(item, Edition) and item.release_date:
            s.append(f"release_date:{item.release_date}")
        for a in ["author", "artist", "director", "host"]:
            if hasattr(item, a) and getattr(item, a):
                s.append(f"{a}:{'/'.join(getattr(item, a))}")
        return " ".join(s)

    def get_item_links(self, item: Item) -> str:
        links = [item.absolute_url]
        for ext in item.external_resources.all():
            links.append(ext.url)
        return " ".join(links)

    @staticmethod
    def get_checkin_source(checkin: Checkin) -> str:
        """Which piece on the related item tells where it was seen: "mark" or
        "review", then "past" for the visit of an earlier finish, and
        "private" when only the owner sees the place."""
        source = checkin.source_piece
        if isinstance(source, Review):
            words = ["review"]
        elif isinstance(source, ShelfMember):
            words = ["mark"] + (["past"] if checkin.past_visit else [])
        else:
            return ""
        if checkin.place_private_for(source.visibility):
            words.append("private")
        return " ".join(words)

    def write_checkins(self, path: str) -> int:
        checkins = (
            Checkin.objects.filter(owner=self.user.identity)
            .prefetch_related("item", "related_item")
            .order_by("created_time")
        )
        count = 0
        with open(path, "w") as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(_checkin_heading)
            for checkin in checkins:
                count += 1
                item = checkin.item
                related = checkin.related_item
                writer.writerow(
                    [
                        item.display_title,
                        self.get_item_info(item),
                        self.get_item_links(item),
                        checkin.created_time.isoformat(),
                        checkin.content,
                        self.get_item_links(related) if related else "",
                        self.get_checkin_source(checkin),
                    ]
                )
        return count

    def write_events(self, path: str) -> int:
        events = (
            Event.objects.filter(owner=self.user.identity, local=True)
            .select_related("place")
            .order_by("start_time")
        )
        if not events.exists():
            return 0
        count = 0
        with open(path, "w") as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(_event_heading)
            for event in events:
                count += 1
                place = event.shown_place
                related = event.shown_related_item
                writer.writerow(
                    [
                        event.title,
                        event.start_time.isoformat(),
                        event.end_time.isoformat() if event.end_time else "",
                        event.timezone,
                        "1" if event.all_day else "",
                        event.status,
                        place.display_title if place else "",
                        self.get_item_info(place) if place else "",
                        self.get_item_links(place) if place else "",
                        event.location_name,
                        event.address,
                        event.online_url,
                        self.get_item_links(related) if related else "",
                        event.created_time.isoformat(),
                        "|".join(event.normalized_tags),
                        event.body,
                    ]
                )
        return count

    def run(self):
        user = self.user
        temp_dir = tempfile.mkdtemp()
        temp_folder_path = os.path.join(temp_dir, self.filename)
        os.makedirs(temp_folder_path)
        total = 0
        posted = set(
            PiecePost.objects.filter(
                piece__in=ShelfMember.objects.filter(owner=user.identity)
            ).values_list("piece_id", flat=True)
        )
        visit_times = {
            c.uuid: c.created_time.isoformat()
            for c in Checkin.objects.filter(owner=user.identity)
        }
        for category in [
            ItemCategory.Movie,
            ItemCategory.TV,
            ItemCategory.Music,
            ItemCategory.Book,
            ItemCategory.Game,
            ItemCategory.Podcast,
            ItemCategory.Performance,
            ItemCategory.Exhibition,
            ItemCategory.Place,
        ]:
            q = q_item_in_category(category)
            csv_file_path = os.path.join(temp_folder_path, f"{category}")
            marks = (
                ShelfMember.objects.filter(owner=user.identity)
                .filter(q)
                .order_by("created_time")
            )
            with open(csv_file_path + "_mark.csv", "w") as csvfile:
                writer = csv.writer(csvfile)
                writer.writerow(_mark_heading)
                for mark in marks:
                    total += 1
                    item = mark.item
                    line = [
                        item.display_title,
                        self.get_item_info(item),
                        self.get_item_links(item),
                        mark.created_time.isoformat(),
                        mark.shelf_type,
                        mark.rating_grade,
                        mark.comment_text,
                        "|".join(mark.tags),
                        # the visit time of the check-in that made the mark,
                        # while the mark has no post of its own
                        ""
                        if mark.pk in posted
                        else visit_times.get(
                            mark.metadata.get(MADE_BY_CHECKIN_KEY) or "", ""
                        ),
                    ]
                    writer.writerow(line)
            reviews = (
                Review.objects.filter(owner=user.identity)
                .filter(q)
                .order_by("created_time")
            )
            with open(csv_file_path + "_review.csv", "w") as csvfile:
                writer = csv.writer(csvfile)
                writer.writerow(_review_heading)
                for review in reviews:
                    total += 1
                    item = review.item
                    line = [
                        item.display_title,
                        self.get_item_info(item),
                        self.get_item_links(item),
                        review.created_time.isoformat(),
                        review.title,
                        review.body,
                    ]
                    writer.writerow(line)
            with open(csv_file_path + "_note.csv", "w") as csvfile:
                writer = csv.writer(csvfile)
                writer.writerow(_note_heading)
                notes = (
                    Note.objects.filter(owner=user.identity)
                    .filter(q)
                    .order_by("created_time")
                )
                for note in notes:
                    total += 1
                    item = note.item
                    line = [
                        item.display_title,
                        self.get_item_info(item),
                        self.get_item_links(item),
                        note.created_time.isoformat(),
                        note.progress_display,
                        note.title,
                        note.content,
                    ]
                    writer.writerow(line)
            if category == ItemCategory.Place:
                total += self.write_checkins(csv_file_path + "_checkin.csv")
        total += self.write_events(os.path.join(temp_folder_path, "event.csv"))

        key = generate_media_key(settings.EXPORT_FILE_PATH_ROOT, f"{self.filename}.zip")
        with media_file_writer(key) as filename:
            shutil.make_archive(filename[:-4], "zip", temp_folder_path)
        self.metadata["file"] = key
        self.metadata["total"] = total
        self.message = f"{total} records exported."
        self.save()
