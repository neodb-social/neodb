"""Registry of user-uploaded files embedded in journal content.

Every upload that ends up inside a markdown body (Article / Review /
Collection brief) or attached to a Note gets a row here, so the site can
answer "which files does this user own", "which pieces use this file" and
"what can be reclaimed when an account is deleted" -- none of which is
answerable from a bare URL sitting in a markdown body.

Registration happens *before* the URL is embedded: the upload endpoints
(``journal.views.common.upload_image`` and the ``/api/me/attachment/``
API) create the row and hand back its URL, and saving the piece links the
row to it via :func:`link_attachments_to_piece`.

Note attachments arrive from the other direction -- they are uploaded to
takahe through the Mastodon API, not to us -- so :meth:`Attachment.sync_from_post`
copies media from *local* posts into our own storage (duplication is
intentional: takahe hard-prunes posts, and the copy is what keeps the note
renderable afterwards). Media on remote posts is never downloaded; it gets
a pointer row carrying the URLs takahe already serves it under, mirroring
how takahe's own ``PostAttachment`` represents media it has not cached.

The legacy ``Note.attachments`` JSON is deprecated: nothing reads or writes
it except the backfill in ``journal.jobs.migrations``, which also holds the
helpers for it. The column can be dropped in a later release.
"""

import logging
import mimetypes
import os
import re
import uuid
from typing import TYPE_CHECKING, Any

from django import forms
from django.conf import settings
from django.core.files.base import File
from django.core.files.storage import Storage, default_storage, storages
from django.db import models
from django.utils import timezone

from common.models.misc import MISSING_COVER
from takahe.uris import proxy_capability
from takahe.utils import Takahe
from users.models import APIdentity

from .renderers import RE_MD_IMAGE, normalize_image_src

logger = logging.getLogger(__name__)

# The images that every upload endpoint accepts. Mirrored by the editor's
# imageAccept / imageMaxSize in markdown_editor.html: that list is the file
# picker's accept filter, so anything missing there cannot be uploaded from
# the toolbar however permissive this set is.
ALLOWED_IMAGE_TYPES = {
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/avif",
}
MAX_IMAGE_SIZE = 10 * 1024 * 1024  # 10MB

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import ManyRelatedManager

    from takahe.models import Post, PostAttachment

    from .common import Piece


def generate_attachment_path(identity_id: int | str, ext: str) -> str:
    """Storage-relative upload path: ``upload/<identity_id>/<year>/<uuid>.<ext>``

    Kept identical to the layout uploads have always used, so pre-existing
    files can be adopted by the registry in place without moving bytes.
    """
    year = timezone.now().strftime("%Y")
    return f"upload/{identity_id}/{year}/{uuid.uuid4()}.{ext.lstrip('.')}"


# ``source`` values are the dedupe key, and the column is varchar(500), so
# every one is truncated at construction -- a lookup built from an untruncated
# string could never match the row that was stored, which would make the
# dedupe silently fail and duplicate on every pass.
SOURCE_MAX_LENGTH = 500

# takahe's PostAttachment.remote_url is varchar(2500) in the real schema
# (activities migration 0020), even though neodb/takahe/models.py still
# mirrors it as 500. Matching the real column matters: truncating a longer
# remote URL would store a broken one, and these rows are what the note
# renders, so its media would break.
REMOTE_URL_MAX_LENGTH = 2500


_PROXY_URL_RE = re.compile(r"/proxy/post_attachment/(\d+)/$")


def source_for_post_attachment(pk: int) -> str:
    """Settled ``source`` for a takahe ``PostAttachment``: copy done, or the
    media is remote and never will be copied."""
    return f"takahe:{pk}"[:SOURCE_MAX_LENGTH]


def pending_source_for_post_attachment(pk: int) -> str:
    """``source`` for local media whose copy failed and should be retried."""
    return f"takahe-pending:{pk}"[:SOURCE_MAX_LENGTH]


def takahe_attachment_urls(atta: "PostAttachment") -> tuple[str, str]:
    """``(full, preview)`` absolute URLs for a takahe attachment, never raising.

    Mirrors ``PostAttachment.full_url()`` / ``thumbnail_url()`` but resolves
    the absolute form here: ``field.url`` raises when a storage has no base
    URL, and this runs inside ``Note.update_by_ap_object``, where that would
    take inbound federation of every note with media down with it. It also
    absolutizes against ``SITE_INFO["site_url"]``, which a deployment can
    point elsewhere, and gates the proxy fallback on images, as below.
    """
    site = settings.SITE_INFO["site_url"].rstrip("/")

    def _abs(url: str) -> str:
        if not url:
            return ""
        if url.startswith(("http://", "https://")):
            return url
        return site + (url if url.startswith("/") else "/" + url)

    def _field_url(field: Any) -> str:
        # .url itself raises when a storage has no base_url configured
        try:
            return _abs(field.url) if field else ""
        except Exception as e:
            # every other degradation in this module logs; without this a
            # storage misconfiguration would silently strip media from every
            # note with no trace of why
            logger.warning(
                f"attachment url unreadable {getattr(field, 'name', '')} {e}"
            )
            return ""

    file_url = _field_url(atta.file)
    thumb_url = _field_url(atta.thumbnail)
    remote = atta.remote_url or ""
    # takahe proxies an uncached remote *image* rather than hotlinking it, which
    # keeps the viewer's IP away from the origin. The gate is deliberate and is
    # a considered divergence from ``thumbnail_url()``, which falls back to the
    # proxy unconditionally: the proxy view is "images only, videos should
    # always be offloaded to remote" and raises Http404 for anything else
    # (takahe/mediaproxy/views.py:145-156). Mirroring it for a non-image would
    # emit a URL that 404s by design, so non-images fall through to remote --
    # which is what that docstring says takahe intends anyway.
    # Stored without its capability, which ``Attachment`` adds on read: a
    # signature kept in the row would go stale when the secret key changes.
    proxy = _abs(f"/proxy/post_attachment/{atta.pk}/") if atta.is_image() else ""
    full = file_url or proxy or remote
    preview = thumb_url or file_url or proxy or remote
    return full, preview


class Attachment(models.Model):
    """A file uploaded by a user, optionally embedded in one or more pieces."""

    if TYPE_CHECKING:
        # implicit FK attname; declared so the ownership checks can read it
        # without pulling the related row
        owner_id: int

    uid = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    owner = models.ForeignKey(
        APIdentity, on_delete=models.CASCADE, related_name="attachments"
    )
    # An image pasted into two different reviews is one upload used twice, so
    # the link is many-to-many: an FK would silently drop the second use and
    # make "is this file still referenced" unanswerable. An empty set is a
    # meaningful state -- either uploaded but not yet embedded, or orphaned
    # by an edit that removed it.
    pieces = models.ManyToManyField(
        "journal.Piece", related_name="attachment_records", blank=True
    )
    # Nullable: media on a remote post is not downloaded, so such a row
    # carries only its remote URLs. unique so adopting an existing path twice
    # cannot create a duplicate row.
    file = models.FileField(upload_to="upload/", max_length=500, null=True, blank=True)
    thumbnail = models.FileField(
        upload_to="upload/", max_length=500, null=True, blank=True
    )
    # Where to read an undownloaded attachment from. Both are needed because
    # note cards render the preview and the lightbox from different URLs.
    remote_url = models.CharField(
        max_length=REMOTE_URL_MAX_LENGTH, blank=True, default=""
    )
    remote_preview_url = models.CharField(
        max_length=REMOTE_URL_MAX_LENGTH, blank=True, default=""
    )
    mimetype = models.CharField(max_length=200, blank=True, default="")
    size = models.PositiveBigIntegerField(default=0)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    # Playback length in seconds for audio/video uploads; None for images.
    duration = models.FloatField(null=True, blank=True)
    description = models.TextField(blank=True, default="")
    # Provenance of a copied file, e.g. ``takahe:1234``. Not unique -- a
    # re-run of the backfill duplicating a row is tolerable -- but indexed:
    # the ongoing Note sync runs on *every* post fetch and uses this to avoid
    # re-copying the same takahe media on each edit.
    source = models.CharField(max_length=500, blank=True, default="", db_index=True)
    created_time = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Rows are created in the order the media appears (post order for note
        # attachments), and note templates key their lightbox anchors off
        # forloop.counter, so a stable sequence is required rather than
        # cosmetic. Declared here, not as an order_by() at the read site, so a
        # prefetch_related is honoured instead of being defeated by a re-sort.
        ordering = ["created_time", "pk"]
        indexes = [
            models.Index(fields=["owner", "created_time"]),
        ]
        constraints = [
            # Partial, not a plain unique=True on the field. A pointer row
            # (remote media, never downloaded) leaves ``file`` unset, and
            # Django writes that as '' rather than NULL -- verified: the second
            # such row raises "Key (file)=() already exists". A table-wide
            # unique index therefore allowed exactly one pointer row in total,
            # which would abort note sync and the backfill for everyone.
            models.UniqueConstraint(
                fields=["file"],
                condition=~models.Q(file="") & models.Q(file__isnull=False),
                name="attachment_file_unique_when_set",
            ),
        ]

    def __str__(self) -> str:
        return f"Attachment:{self.uid}:{self.file.name or self.remote_url}"  # pyrefly: ignore[missing-attribute]

    @property
    def uuid(self) -> str:
        return self.uid.hex

    def _with_proxy_capability(self, url: str) -> str:
        """Complete a stored takahe proxy URL with its access capability.

        Only for a row this site made from that very takahe attachment:
        ``source`` is never taken from user input, whereas ``remote_url`` can
        come from an imported archive, and signing an id named there would
        hand out the capability for someone else's media.
        """
        m = _PROXY_URL_RE.search(url)
        if not m:
            return url
        pk = int(m[1])
        if self.source not in (
            source_for_post_attachment(pk),
            pending_source_for_post_attachment(pk),
        ):
            return url
        return url + proxy_capability("post_attachment", pk)

    @property
    def url(self) -> str:
        """Full-size URL. Falls back to ``remote_url`` for undownloaded media."""
        if self.file:
            return self.file.url
        return self._with_proxy_capability(self.remote_url)

    @property
    def preview_url(self) -> str:
        """Preview URL, falling back to the full-size one.

        Note cards render the thumbnail from ``preview_url`` and the lightbox
        from ``url``; keeping both means switching them from the legacy JSON
        to these rows needs no template change.
        """
        if self.thumbnail:
            return self.thumbnail.url
        if self.remote_preview_url:
            return self._with_proxy_capability(self.remote_preview_url)
        return self.url

    @property
    def type(self) -> str:
        """Media class -- ``image`` / ``video`` / ``audio`` / ``unknown``.

        Matches the ``type`` key of the legacy ``Note.attachments`` JSON so
        both shapes render through the same template branch.
        """
        return (self.mimetype or "unknown").split("/")[0]

    def to_json(self) -> dict[str, Any]:
        """Legacy ``Note.attachments`` JSON entry for this row.

        The urls are whatever the storage served, absolute or a path, and
        every reader of this column takes both.
        """
        return {
            "type": self.type,
            "mimetype": self.mimetype,
            "url": self.url,
            "preview_url": self.preview_url,
        }

    def to_post_attachment(self) -> "PostAttachment | None":
        """Upload this row's file to takahe as a post attachment.

        Stamps ``source`` with the new attachment's id, so the row is never
        uploaded twice and ``sync_from_post`` later dedupes onto it instead of
        copying the media back. Returns None for a pointer row (no file) or a
        failed upload, which is logged rather than raised so a caller building
        a post never aborts over one file.
        """
        if not self.file:
            return None
        filename = os.path.basename(self.file.name or "") or "attachment"
        mimetype = self.mimetype or mimetypes.guess_type(filename)[0] or ""
        try:
            with self.file.open("rb") as f:
                if mimetype.startswith("image/"):
                    pa = Takahe.upload_image(
                        self.owner_id, filename, f.read(), mimetype, self.description
                    )
                else:
                    pa = Takahe.upload_attachment(
                        self.owner_id, filename, f, mimetype, self.description
                    )
        except Exception as e:
            logger.warning(f"error uploading attachment {self}: {e}")
            return None
        self.source = source_for_post_attachment(pa.pk)
        self.save(update_fields=["source"])
        return pa

    def clear_cover_references(self) -> int:
        """Reset any cover naming this file back to the default.

        A cover is an ImageField holding a storage path, so it can name the
        same file as an attachment row. Deleting the bytes without clearing
        those would leave the piece -- and the ``CatalogCollection`` that
        ``Collection.save`` mirrors the cover into -- rendering a missing
        image.

        Written with queryset ``update()`` rather than ``save()``: saving a
        Collection re-mirrors and re-posts it, and saving a piece here would
        fire federation for what is a cleanup, not an edit. The catalog mirror
        is therefore updated explicitly rather than via that side effect.
        """
        name = self.file.name if self.file else ""
        if not name:
            return 0
        # imported here: catalog imports journal models at module scope, so a
        # top-level import would close the cycle
        from catalog.models import CatalogCollection

        from .article import Article
        from .collection import Collection

        cleared = 0
        for model in (Article, Collection, CatalogCollection):
            cleared += model.objects.filter(cover=name).update(cover=MISSING_COVER)
        if cleared:
            logger.info(f"{self} cleared {cleared} cover reference(s) before delete")
        return cleared

    def owns_stored_file(self, name: str) -> bool:
        """True when ``name`` is a path this row's owner may have written.

        The adoption side refuses a path that is not the owner's, but nothing
        stopped the *deletion* side from acting on a row that names one anyway
        -- a row written before that guard, or by any future caller of
        ``adopt``. Deleting bytes is the irreversible half, so it re-checks
        rather than trusting the row.
        """
        return is_owned_upload(name, self.owner_id)

    def delete_files(self) -> None:
        """Remove the stored blobs. Best-effort; missing files are ignored.

        Only paths under the owner's own ``upload/<id>/`` prefix are touched:
        deletion is irreversible, so a row naming anything else is left alone
        and logged rather than acted on.

        Covers naming this file are reset first, so nothing is left pointing
        at bytes that are about to disappear.
        """
        try:
            self.clear_cover_references()
        except Exception as e:
            logger.warning(f"{self} cover reference cleanup error {e}")
        for f in (self.thumbnail, self.file):
            if not f:
                continue
            name = f.name or ""
            if not self.owns_stored_file(name):
                logger.warning(
                    f"{self} refusing to delete {name}: not under "
                    f"upload/{self.owner_id}/"
                )
                continue
            try:
                f.delete(save=False)
            except Exception as e:
                logger.warning(f"{self} file delete error {e}")

    def delete(self, *args, **kwargs):
        """Reclaim the bytes whenever the row goes.

        Deleting the file used to be the caller's job, so only the API
        endpoint did it and anything else -- a direct ``.delete()``, a row
        removed by other cleanup -- left the blob orphaned with nothing left
        pointing at it to find it by.

        Note a queryset ``.delete()`` does not route through here; the
        identity sweep in ``journal.models.utils`` reclaims files itself
        before its bulk delete for that reason.
        """
        self.delete_files()
        return super().delete(*args, **kwargs)

    # --- registration -----------------------------------------------------

    @classmethod
    def register(
        cls,
        owner: APIdentity,
        content: File,
        ext: str,
        mimetype: str = "",
        description: str = "",
        width: int | None = None,
        height: int | None = None,
        duration: float | None = None,
    ) -> "Attachment":
        """Store ``content`` and register it as an upload owned by ``owner``."""
        rel_path = generate_attachment_path(owner.pk, ext)
        saved_path = default_storage.save(rel_path, content)
        return cls.objects.create(
            owner=owner,
            file=saved_path,
            mimetype=mimetype or mimetypes.guess_type(saved_path)[0] or "",
            size=getattr(content, "size", 0) or 0,
            width=width,
            height=height,
            duration=duration,
            description=description,
        )

    @staticmethod
    def validate_image(file: File) -> tuple[File, str, int | None, int | None]:
        """The file, its extension, width and height, for an uploaded image.

        Raises ValueError when the file is too large, does not decode as an
        image, or is of a type not accepted.
        """
        if (file.size or 0) > MAX_IMAGE_SIZE:
            raise ValueError("File too large")
        # Validate by decoding rather than trusting the declared content type,
        # and take the extension from the detected format so the stored path is
        # meaningful even for an extension-less upload.
        try:
            f = forms.ImageField().to_python(file)
        except forms.ValidationError:
            f = None
        if f is None:
            raise ValueError("Invalid image file")
        image = getattr(f, "image", None)  # set by ImageField.to_python
        fmt = (image.format or "").lower() if image else ""
        ext = {"jpeg": "jpg"}.get(fmt, fmt)
        mimetype = f"image/{'jpeg' if ext == 'jpg' else ext}"
        if not ext or mimetype not in ALLOWED_IMAGE_TYPES:
            raise ValueError("Unsupported image type")
        width, height = image.size if image else (None, None)
        f.seek(0)
        return f, ext, width, height

    @classmethod
    def register_image(
        cls, owner: APIdentity, file: File, description: str = ""
    ) -> "Attachment":
        """Validate an uploaded image and register it; see validate_image."""
        f, ext, width, height = cls.validate_image(file)
        mimetype = f"image/{'jpeg' if ext == 'jpg' else ext}"
        return cls.register(
            owner,
            f,
            ext,
            mimetype=mimetype,
            description=description,
            width=width,
            height=height,
        )

    @classmethod
    def adopt(cls, owner: APIdentity, rel_path: str) -> "Attachment | None":
        """Register an already-stored file in place, without copying bytes.

        Used to bring pre-existing body images into the registry. Returns
        ``None`` when the path holds no file, so a body referencing media
        that has since been deleted does not create a dangling row.

        Refuses a traversal path outright: this is what turns a path into an
        owned row, so it must never accept one that resolves elsewhere.
        """
        if has_unsafe_segments(rel_path):
            logger.warning(f"refusing to adopt unsafe attachment path {rel_path}")
            return None
        try:
            if not default_storage.exists(rel_path):
                return None
            size = default_storage.size(rel_path)
        except Exception as e:
            logger.warning(f"attachment adopt {rel_path} error {e}")
            return None
        attachment, _ = cls.objects.get_or_create(
            file=rel_path,
            defaults={
                "owner": owner,
                "mimetype": mimetypes.guess_type(rel_path)[0] or "",
                "size": size,
            },
        )
        return attachment

    # --- takahe media -----------------------------------------------------

    @classmethod
    def copy_into_storage(
        cls, owner_id: int, storage: Storage, name: str, ext_hint: str = ""
    ) -> tuple[str, int] | None:
        """Copy a takahe file into our storage as ``(new_path, size)``.

        ``None`` when the source cannot be read. Always a real byte copy, not
        a rename: locally the two storages are different filesystem roots, and
        on S3 they share a bucket but the copy is the whole point -- takahe
        hard-prunes posts and takes its media with them.

        Streams rather than buffering: an audio or video attachment can be
        large and the backfill walks many notes in one worker.
        """
        if not name:
            return None
        ext = (os.path.splitext(name)[1] or ext_hint).lstrip(".") or "bin"
        dest = generate_attachment_path(owner_id, ext)
        try:
            size = storage.size(name)
        except Exception as e:
            logger.warning(f"attachment source {name} unreadable {e}")
            return None
        if not size:
            return None
        try:
            with storage.open(name, "rb") as src:
                saved = default_storage.save(
                    dest, File(src, name=os.path.basename(name))
                )
        except Exception as e:
            logger.warning(f"attachment copy {name} error {e}")
            return None
        return saved, size

    @classmethod
    def from_post_attachment(
        cls, owner: APIdentity, atta: "PostAttachment", copy_file: bool = True
    ) -> "Attachment | None":
        """Register one takahe ``PostAttachment``, copying it when local.

        Deduped on ``source``, because this runs on every post fetch: a note
        edited through the Mastodon API must not re-copy its images each time.
        With ``copy_file=False`` (a remote post) nothing is downloaded; the
        row records the URLs takahe already serves the media under.
        """
        source = source_for_post_attachment(atta.pk)
        pending = pending_source_for_post_attachment(atta.pk)
        existing = cls.objects.filter(owner=owner, source__in=[source, pending]).first()
        # A settled row is one we don't need to touch again: the copy landed,
        # or the media is remote and was never going to be copied.
        if existing and (existing.file or not copy_file):
            return existing
        mimetype = atta.mimetype or ""
        ext_hint = mimetypes.guess_extension(mimetype) or ""
        takahe_storage = storages["takahe"]
        copied = (
            cls.copy_into_storage(
                owner.pk, takahe_storage, atta.file.name or "", ext_hint
            )
            if copy_file and atta.file
            else None
        )
        copied_thumb = (
            cls.copy_into_storage(
                owner.pk, takahe_storage, atta.thumbnail.name or "", ext_hint
            )
            if copied and atta.thumbnail
            else None
        )
        if existing:
            # A retry of a previously failed local copy. Upgrade the pending
            # row in place rather than adding a second one.
            if not copied:
                return existing
            existing.file = copied[0]
            existing.thumbnail = copied_thumb[0] if copied_thumb else None
            existing.size = copied[1]
            existing.source = source
            existing.save(update_fields=["file", "thumbnail", "size", "source"])
            return existing
        fields: dict[str, Any] = {
            "owner": owner,
            "mimetype": mimetype,
            "width": atta.width,
            "height": atta.height,
            "description": atta.name or "",
        }
        if not copied:
            full, preview = takahe_attachment_urls(atta)
            if not full:
                return None
            # A failed copy of *local* media is not a settled outcome -- takahe
            # hard-prunes posts, so silently giving up would forfeit the exact
            # guarantee this copy exists for. Mark it pending so the next sync
            # retries, rather than tagging it with the settled source and
            # having the dedupe check treat it as done forever.
            return cls.objects.create(
                remote_url=full[:REMOTE_URL_MAX_LENGTH],
                remote_preview_url=preview[:REMOTE_URL_MAX_LENGTH],
                source=pending if copy_file else source,
                **fields,
            )
        return cls.objects.create(
            file=copied[0],
            thumbnail=copied_thumb[0] if copied_thumb else None,
            size=copied[1],
            source=source,
            **fields,
        )

    @classmethod
    def pointer_for_url(
        cls, owner: APIdentity, url: str, mimetype: str = "", preview_url: str = ""
    ) -> "Attachment | None":
        """A row for media we hold no file of, deduped on the URL.

        Used when an archive entry carries a URL but no file, so the note keeps
        the attachment rather than dropping it.
        """
        url = (url or "").strip()[:REMOTE_URL_MAX_LENGTH]
        if not url:
            return None
        existing = cls.objects.filter(owner=owner, remote_url=url, file="").first()
        if existing:
            return existing
        return cls.objects.create(
            owner=owner,
            remote_url=url,
            remote_preview_url=(preview_url or "")[:REMOTE_URL_MAX_LENGTH],
            mimetype=mimetype or "",
        )

    @classmethod
    def sync_from_post(cls, piece: "Piece", post: "Post") -> list["Attachment"]:
        """Reconcile ``piece``'s links against the attachments of ``post``.

        Returns the rows in post order so callers can rebuild a display list.

        Reconciles rather than only adding. The legacy ``attachments`` JSON
        this replaces was rebuilt from scratch on every save, so deleting an
        image from a post through the Mastodon API made it disappear from the
        note. Add-only would leave the row linked forever and, because
        ``Note.attachment_list`` prefers rows once any exist, the note card
        would keep showing an image the author removed.

        Pruning is scoped to rows sourced from this post's own attachments.
        Rows from other sources -- a web/API upload (empty ``source``), or a
        copy the backfill made from the legacy JSON of an already-pruned post
        (``takahe-media:``/``url:``) -- are left alone; they are not described
        by ``post.attachments`` and unlinking them here would destroy exactly
        the media that has no other source left.
        """
        owner = piece.owner
        attachments: list[Attachment] = []
        current: set[str] = set()
        for atta in post.attachments.all():
            current.add(source_for_post_attachment(atta.pk))
            current.add(pending_source_for_post_attachment(atta.pk))
            a = cls.from_post_attachment(owner, atta, copy_file=post.local)
            if a:
                attachments.append(a)
        if attachments:
            piece.attachment_records.add(*attachments)
        stale = [
            a
            for a in piece.attachment_records.all()
            if a.source.startswith(("takahe:", "takahe-pending:"))
            and a.source not in current
        ]
        if stale:
            piece.attachment_records.remove(*stale)
        return attachments

    # --- piece linkage ----------------------------------------------------

    @classmethod
    def resolve_body_paths(cls, *texts: str) -> set[str]:
        """Storage-relative paths of the local media embedded in ``texts``.

        External URLs and anything that does not resolve under ``MEDIA_URL``
        are skipped: they are not ours to register.
        """
        paths: set[str] = set()
        for text in texts:
            for m in RE_MD_IMAGE.finditer(text or ""):
                normalized = normalize_image_src(m.group(2).strip())
                if not normalized or not normalized.startswith(settings.MEDIA_URL):
                    continue
                rel_path = normalized[len(settings.MEDIA_URL) :]
                # dropped here as well as in the owner check, so a traversal
                # path cannot reach adopt() or a file= lookup by any route
                if rel_path and not has_unsafe_segments(rel_path):
                    paths.add(rel_path)
        return paths


def has_unsafe_segments(path: str) -> bool:
    """True when a storage path contains segments that could redirect it.

    ``normalize_image_src`` preserves ``..`` -- ``urlparse`` does not collapse
    dot segments -- and Django's ``safe_join`` only rejects paths escaping
    MEDIA_ROOT, so ``upload/<mine>/../../<yours>`` stays inside it and resolves
    to somebody else's file. Verified: ``default_storage.exists()`` returns
    True for exactly that shape.

    Left unchecked, a lexical owner test passes such a path, the file is
    adopted as the embedder's own, and the attachment DELETE endpoint and the
    account-deletion sweep will then delete media they do not own.
    """
    return any(seg in ("", ".", "..") for seg in path.split("/"))


def is_owned_upload(path: str, owner_id: int) -> bool:
    """True when ``path`` is an upload belonging to ``owner_id``.

    Upload paths are ``upload/<identity_id>/<year>/<uuid>.<ext>``, so the
    owner is readable from the path itself. Registering only the owner's own
    files keeps a hotlink -- user B embedding the URL of user A's image, which
    ``normalize_image_src`` happily accepts -- from claiming A's file for B.
    Without this, deleting B's account would delete A's image, and A deleting
    theirs would silently break B's page. Such a hotlink simply stays
    unregistered, exactly as it was before the registry existed.

    The path is only trustworthy once it cannot redirect elsewhere, so a
    traversal segment disqualifies it outright; see
    :func:`has_unsafe_segments`.
    """
    if has_unsafe_segments(path):
        return False
    parts = path.split("/")
    return len(parts) > 2 and parts[0] == "upload" and parts[1] == str(owner_id)


def link_attachments_to_piece(piece: "Piece", *texts: str) -> None:
    """Sync ``piece``'s attachment links against the media it embeds.

    Called from the local-author save paths (never from inbound federation).
    Newly referenced uploads are linked, and links to media the edit removed
    are dropped -- the row itself survives, unlinked, so an accidental
    removal is recoverable and a shared upload stays alive for the other
    pieces still using it.

    Registers any embedded path that has no row yet, which keeps content
    written before the registry existed (or restored by an importer) from
    staying invisible to it.
    """
    owner = piece.owner
    paths = {
        p for p in Attachment.resolve_body_paths(*texts) if is_owned_upload(p, owner.pk)
    }
    linked: dict[str, Attachment] = {}
    for a in piece.attachment_records.all():
        name = a.file.name if a.file else None
        if name:
            linked[name] = a
    for path in paths - set(linked):
        attachment = Attachment.objects.filter(file=path).first() or Attachment.adopt(
            owner, path
        )
        if attachment:
            piece.attachment_records.add(attachment)
    stale = [a for name, a in linked.items() if name not in paths]
    if stale:
        piece.attachment_records.remove(*stale)


class PostMediaMixin:
    """Media of a piece kept in the registry and shown on its post."""

    if TYPE_CHECKING:
        attachment_records: "ManyRelatedManager[Attachment, Any]"
        latest_post: "Post | None"

    # True when the registry rows describe the post's media exactly,
    # including "none"
    post_media_from_records: bool = False

    @property
    def attachment_list(self) -> list[Attachment]:
        """Registry rows to render, in creation order."""
        # .all() so a prefetch is honored; Attachment.Meta.ordering keeps the
        # sequence stable, which the templates depend on (their lightbox
        # anchors are keyed off forloop.counter)
        return list(self.attachment_records.all())

    def _build_post_attachments(self) -> list | None:
        """Takahe attachments matching the registry rows, or None to keep.

        Runs only when ``post_media_from_records`` is set. Rows already on the
        post are kept, files not on it are uploaded, and post media no row
        describes is dropped -- an empty list clears the post. Pointer rows
        have no file and cannot be posted.
        """
        if not self.post_media_from_records:
            return None
        post = self.latest_post
        on_post: dict[str, "PostAttachment"] = {}
        for pa in post.attachments.all() if post else []:
            # both source forms sync_from_post writes
            on_post[source_for_post_attachment(pa.pk)] = pa
            on_post[pending_source_for_post_attachment(pa.pk)] = pa
        attachments = []
        for a in self.attachment_records.all():
            if a.source in on_post:
                attachments.append(on_post[a.source])
            else:
                pa = a.to_post_attachment()
                if pa:
                    attachments.append(pa)
        return attachments
