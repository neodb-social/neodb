import csv
import logging
import os
import tempfile
import zipfile
from typing import Dict

from django.utils import timezone

from catalog.models import ItemCategory, Place
from journal.models import (
    Checkin,
    Event,
    Mark,
    Note,
    Review,
    ShelfManager,
    ShelfMember,
)
from journal.models.checkin import MADE_BY_CHECKIN_KEY, PLACE_PRIVATE_KEY
from journal.models.common import VisibilityType
from journal.models.event import kept_online_url

from .base import (
    BaseImporter,
    MAX_TEXT_EXPORT_MEMBERS,
    MAX_TEXT_EXPORT_SIZE,
    extract_zip_safely,
)

logger = logging.getLogger(__name__)

# The members run() reads, and therefore the only ones worth accepting.
_CSV_CATEGORIES = [
    ItemCategory.Movie,
    ItemCategory.TV,
    ItemCategory.Music,
    ItemCategory.Book,
    ItemCategory.Game,
    ItemCategory.Podcast,
    ItemCategory.Performance,
    ItemCategory.Exhibition,
    ItemCategory.Place,
]
_CSV_FILE_TYPES = ["mark", "review", "note", "checkin"]
_CSV_EVENT_FILE = "event.csv"
_CSV_MEMBER_NAMES = frozenset(
    f"{category}_{file_type}.csv"
    for category in _CSV_CATEGORIES
    for file_type in _CSV_FILE_TYPES
) | {_CSV_EVENT_FILE}


class CsvImporter(BaseImporter):
    class Meta:
        app_label = "journal"  # workaround bug in TypedModel

    @classmethod
    def validate_file(cls, uploaded_file) -> bool:
        """Reject anything that is not a NeoDB CSV archive.

        Keyed on the same member names run() reads, so an archive that would
        import zero rows and still report success is rejected up front.
        """
        try:
            if not zipfile.is_zipfile(uploaded_file):
                return False
            uploaded_file.seek(0)
            with zipfile.ZipFile(uploaded_file, "r") as z:
                return not _CSV_MEMBER_NAMES.isdisjoint(z.namelist())
        except Exception:
            return False
        finally:
            try:
                uploaded_file.seek(0)
            except Exception:
                pass

    def import_mark(self, row: Dict[str, str]) -> str:
        """Import a mark from a CSV row.

        Returns:
            str: 'imported', 'skipped', or 'failed' indicating the import result
        """
        try:
            item = self.get_item_by_info_and_links(
                row.get("title", ""),
                row.get("info", ""),
                row.get("links", "").strip().split(),
            )

            if not item:
                logger.error(f"Could not find item: {row.get('links', '')}")
                self.metadata["failed_items"].append(
                    f"Could not find item: {row.get('links', '')}"
                )
                return "failed"

            owner = self.user.identity
            mark = Mark(owner, item)

            shelf_type = self.parse_shelf_type(row.get("status", ""))
            if not ShelfManager.accepts_shelf(shelf_type, item.category):
                logger.warning(f"Skipped {shelf_type} mark of {item}")
                return "skipped"
            rating_grade = None
            if "rating" in row and row["rating"]:
                try:
                    rating_grade = int(float(row["rating"]))
                except ValueError, TypeError:
                    pass

            comment_text = row.get("comment", "")
            tags = self.parse_tags(row.get("tags", ""))

            # Parse timestamp
            created_time = (
                self.parse_datetime(row.get("timestamp", "")) or timezone.now()
            )

            if (
                mark.shelf_type
                and mark.created_time
                and mark.created_time >= created_time
            ):
                # skip if existing mark is newer
                return "skipped"

            # the visit time of the check-in that made the mark, whose post
            # tells about it; the import of that check-in names it
            made_by = self.parse_datetime((row.get("made_by_checkin") or "").strip())
            metadata = None
            if made_by:
                metadata = {
                    **(mark.shelfmember.metadata if mark.shelfmember else {}),
                    MADE_BY_CHECKIN_KEY: Checkin.visit_time(made_by).isoformat(),
                }

            # Update the mark
            mark.update(
                shelf_type,
                comment_text=comment_text,
                rating_grade=rating_grade,
                tags=tags,
                metadata=metadata,
                created_time=created_time,
                visibility=self.metadata.get("visibility", 0),
                publish=made_by is None,
            )
            return "imported"
        except Exception as e:
            logger.error(f"Error importing mark: {e}")
            self.metadata["failed_items"].append(
                f"Error importing mark for {row.get('title', '')}"
            )
            return "failed"

    def import_review(self, row: Dict[str, str]) -> str:
        """Import a review from a CSV row.

        Returns:
            str: 'imported', 'skipped', or 'failed' indicating the import result
        """
        try:
            item = self.get_item_by_info_and_links(
                row.get("title", ""),
                row.get("info", ""),
                row.get("links", "").strip().split(),
            )

            if not item:
                logger.error(f"Could not find item for review: {row.get('links', '')}")
                self.metadata["failed_items"].append(
                    f"Could not find item for review: {row.get('links', '')}"
                )
                return "failed"

            owner = self.user.identity
            review_title = row.get("title", "")  # Second "title" field is review title
            review_content = row.get("content", "")

            # Parse timestamp
            created_time = self.parse_datetime(row.get("timestamp", ""))

            # Check if there's an existing review with the same or newer timestamp
            existing_review = Review.objects.filter(
                owner=owner, item=item, title=review_title
            ).first()
            # Skip if existing review is newer or same age
            if (
                existing_review
                and existing_review.created_time
                and created_time
                and existing_review.created_time >= created_time
            ):
                logger.debug(
                    f"Skipping review import for {item.display_title}: existing review is newer or same age"
                )
                return "skipped"

            # Create/update the review
            Review.update_item_review(
                item,
                owner,
                review_title,
                review_content,
                created_time=created_time,
                visibility=self.metadata.get("visibility", 0),
            )
            return "imported"
        except Exception as e:
            logger.error(f"Error importing review: {e}")
            self.metadata["failed_items"].append(
                f"Error importing review for {row.get('title', '')}: {str(e)}"
            )
            return "failed"

    def import_note(self, row: Dict[str, str]) -> str:
        """Import a note from a CSV row.

        Returns:
            str: 'imported', 'skipped', or 'failed' indicating the import result
        """
        try:
            item = self.get_item_by_info_and_links(
                row.get("title", ""),
                row.get("info", ""),
                row.get("links", "").strip().split(),
            )

            if not item:
                logger.error(f"Could not find item for note: {row.get('links', '')}")
                self.metadata["failed_items"].append(
                    f"Could not find item for note: {row.get('links', '')}"
                )
                return "failed"

            owner = self.user.identity
            title = row.get("title", "")  # Second "title" field is note title
            content = row.get("content", "")
            progress = row.get("progress", "")

            # Parse timestamp
            created_time = self.parse_datetime(row.get("timestamp", ""))

            # Extract progress information
            pt, pv = Note.extract_progress(progress)

            # Check if a note with the same attributes already exists
            existing_notes = Note.objects.filter(
                item=item,
                owner=owner,
                title=title,
                progress_type=pt,
                progress_value=pv,
            )

            # If we have an exact content match, skip this import
            for existing_note in existing_notes:
                if existing_note.content == content:
                    logger.debug(
                        f"Skipping note import for {item.display_title}: duplicate note found"
                    )
                    return "skipped"

            # Create the note if no duplicate is found
            Note.objects.create(
                item=item,
                owner=owner,
                title=title,
                content=content,
                progress_type=pt,
                progress_value=pv,
                created_time=created_time,
                visibility=self.metadata.get("visibility", 0),
            )
            return "imported"
        except Exception as e:
            logger.error(f"Error importing note: {e}")
            self.metadata["failed_items"].append(
                f"Error importing note for {row.get('title', '')}: {str(e)}"
            )
            return "failed"

    def import_checkin(self, row: Dict[str, str]) -> str:
        """Import a check-in from a CSV row.

        The mark of the place has a row of its own, so the check-in does not
        change it.
        """
        # a short row gives None for the columns it lacks
        row = {k: v or "" for k, v in row.items()}
        try:
            links = row.get("links", "").strip().split()
            place = self.get_item_by_info_and_links(
                row.get("title", ""), row.get("info", ""), links
            )
            if not isinstance(place, Place):
                self.metadata["failed_items"].append(
                    f"Could not find place for check-in: {row.get('links', '')}"
                )
                return "failed"
            owner = self.user.identity
            created_time = Checkin.visit_time(
                self.parse_datetime(row.get("timestamp", ""))
            )
            if Checkin.objects.filter(
                owner=owner, item=place, created_time=created_time
            ).exists():
                return "skipped"
            related_links = row.get("related_links", "").strip().split()
            related_item = (
                self.get_item_by_info_and_links("", "", related_links)
                if related_links
                else None
            )
            kind = row.get("source", "").strip().split()
            source = None
            if related_item and kind:
                model = {"mark": ShelfMember, "review": Review}.get(kind[0])
                if model:
                    source = model.objects.filter(
                        owner=owner, item=related_item
                    ).first()
            # "only me" holds even for a visit whose source is not found
            place_private = "private" in kind[1:]
            checkin = Checkin(
                owner=owner,
                item=place,
                content=row.get("content", ""),
                related_item=related_item,
                created_time=created_time,
                visibility=VisibilityType.Private
                if place_private
                else self.metadata.get("visibility", 0),
                metadata={PLACE_PRIVATE_KEY: True} if place_private and source else {},
                source=source,
                past_visit=bool(source and "past" in kind[1:]),
            )
            checkin.settle_import()
            checkin.save()
            checkin.tell_in_source_post()
            checkin.claim_made_mark({created_time.isoformat()})
            return "imported"
        except Exception as e:
            logger.error(f"Error importing check-in: {e}")
            self.metadata["failed_items"].append(
                f"Error importing check-in for {row.get('title', '')}: {str(e)}"
            )
            return "failed"

    def import_event(self, row: Dict[str, str]) -> str:
        """Import an event from a CSV row; its post is sent again."""
        row = {k: v or "" for k, v in row.items()}
        try:
            title = row.get("title", "").strip()
            start = self.parse_datetime(row.get("start_time", ""))
            end = self.parse_datetime(row.get("end_time", ""))
            owner = self.user.identity
            if start is None:
                raise ValueError("no start time")
            if Event.objects.filter(
                owner=owner, title=title, start_time=start
            ).exists():
                return "skipped"
            place_links = row.get("place_links", "").strip().split()
            place = (
                self.get_item_by_info_and_links(
                    row.get("place_title", ""), row.get("place_info", ""), place_links
                )
                if place_links
                else None
            )
            related_links = row.get("related_links", "").strip().split()
            related = (
                self.get_item_by_info_and_links("", "", related_links)
                if related_links
                else None
            )
            event = Event.update_local_event(
                owner,
                title=title,
                body=row.get("content", ""),
                start_time=start,
                end_time=end,
                timezone=row.get("timezone", "") or "UTC",
                all_day=row.get("all_day", "").strip() in ("1", "true", "True"),
                status=row.get("status", "") or "confirmed",
                place=place if isinstance(place, Place) else None,
                location_name=row.get("location_name", ""),
                address=row.get("address", ""),
                online_url=kept_online_url(row.get("online_url", "")),
                related_item=None if isinstance(related, Place) else related,
                visibility=self.metadata.get("visibility", 0),
                tags=self.parse_tags(row.get("tags", "")),
            )
            created = self.parse_datetime(row.get("timestamp", ""))
            if created:
                event.created_time = created
                event.save(
                    update_fields=["created_time"],
                    post_when_save=False,
                    index_when_save=False,
                )
            return "imported"
        except Exception as e:
            logger.error(f"Error importing event: {e}")
            self.metadata["failed_items"].append(
                f"Error importing event {row.get('title', '')}: {str(e)}"
            )
            return "failed"

    def process_csv_file(self, file_path: str, import_function) -> None:
        """Process a CSV file using the specified import function."""
        logger.debug(f"Processing {file_path}")
        with open(file_path, "r") as csvfile:
            reader = csv.DictReader(csvfile)
            for row in reader:
                result = import_function(row)
                self.progress(result)

    def run(self) -> None:
        """Run the CSV import."""
        filename = self.local_path()
        logger.debug(f"Importing {filename}")

        with zipfile.ZipFile(filename, "r") as zipref:
            with tempfile.TemporaryDirectory() as tmpdirname:
                extract_zip_safely(
                    zipref, tmpdirname, MAX_TEXT_EXPORT_SIZE, MAX_TEXT_EXPORT_MEMBERS
                )

                # Count total rows in all CSV files first
                total_rows = 0
                csv_files = []

                for category in _CSV_CATEGORIES:
                    for file_type in _CSV_FILE_TYPES:
                        file_path = os.path.join(
                            tmpdirname, f"{category}_{file_type}.csv"
                        )
                        if os.path.exists(file_path):
                            with open(file_path, "r") as csvfile:
                                row_count = sum(1 for _ in csv.DictReader(csvfile))
                                total_rows += row_count
                                csv_files.append((file_path, file_type))
                file_path = os.path.join(tmpdirname, _CSV_EVENT_FILE)
                if os.path.exists(file_path):
                    with open(file_path, "r") as csvfile:
                        total_rows += sum(1 for _ in csv.DictReader(csvfile))
                    csv_files.append((file_path, "event"))

                # Set the total count in metadata
                self.metadata["total"] = total_rows
                self.message = f"found {total_rows} records to import"
                self.save(update_fields=["metadata", "message"])

                # Now process all files
                for file_path, file_type in csv_files:
                    import_function = getattr(self, f"import_{file_type}")
                    self.process_csv_file(file_path, import_function)

        self.message = f"{self.metadata['imported']} items imported, {self.metadata['skipped']} skipped, {self.metadata['failed']} failed."
        self.save()
