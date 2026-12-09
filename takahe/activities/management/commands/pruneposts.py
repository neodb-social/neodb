import datetime
import sys

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from activities.models import Post
from core.event_time import LONGEST_EVENT, NO_START_KEPT


def running_event_ids(cutoff: datetime.datetime) -> list[int]:
    """Remote Event posts made before ``cutoff`` that are not over."""
    events = Post.objects.filter(
        local=False,
        created__lt=cutoff,
        # anything older is over, whatever it says
        created__gt=timezone.now() - NO_START_KEPT - LONGEST_EVENT,
        type=Post.Types.event,
    ).only("id", "type", "type_data", "created")
    return [post.id for post in events.iterator() if not post.is_over_event()]


class Command(BaseCommand):
    help = "Prunes posts that are old, not local and have no local interaction"

    def add_arguments(self, parser):
        parser.add_argument(
            "--number",
            "-n",
            type=int,
            default=500,
            help="The maximum number of posts to prune at once",
        )

    def handle(self, number: int, *args, **options):
        if not settings.SETUP.REMOTE_PRUNE_HORIZON:
            print("Pruning has been disabled as REMOTE_PRUNE_HORIZON=0")
            sys.exit(2)
        cutoff = timezone.now() - datetime.timedelta(
            days=settings.SETUP.REMOTE_PRUNE_HORIZON
        )
        # Events that are not over stay, as a place page may list them; they
        # are left out of the query so that a batch always makes progress
        running = running_event_ids(cutoff)
        # Find a set of posts that match the initial criteria
        print(f"Running query to find up to {number} old posts...")
        posts = (
            Post.objects.filter(local=False, created__lt=cutoff)
            .exclude(pk__in=running)
            .exclude(
                Q(interactions__identity__local=True)
                | Q(visibility=Post.Visibilities.mentioned)
            )
            .order_by("created")[:number]
        )
        post_ids_and_uris = dict(posts.values_list("object_uri", "id"))
        print(f"  found {len(post_ids_and_uris)}")

        # Fetch all of their replies and exclude any that have local replies
        print("Excluding ones with local replies...")
        replies = Post.objects.filter(
            local=True,
            in_reply_to__in=post_ids_and_uris.keys(),
        ).values_list("in_reply_to", flat=True)
        for reply in replies:
            if reply and reply in post_ids_and_uris:
                del post_ids_and_uris[reply]
        print(f"  narrowed down to {len(post_ids_and_uris)}")

        # Fetch all the posts that they are replies to, and don't delete ones
        # that are replies to local posts
        print("Excluding ones that are replies to local posts...")
        in_reply_tos = (
            Post.objects.filter(id__in=post_ids_and_uris.values())
            .values_list("in_reply_to", flat=True)
            .distinct()
        )
        local_object_uris = Post.objects.filter(
            local=True, object_uri__in=in_reply_tos
        ).values_list("object_uri", flat=True)
        final_post_ids = list(
            Post.objects.filter(id__in=post_ids_and_uris.values())
            .exclude(in_reply_to__in=local_object_uris)
            .values_list("id", flat=True)
        )
        print(f"  narrowed down to {len(final_post_ids)}")

        # Delete them
        if not final_post_ids:
            sys.exit(0)

        print("Deleting...")
        # NeoDB removes the piece it keeps of an event
        for post in Post.objects.filter(id__in=final_post_ids, type=Post.Types.event):
            post.notify_neodb_deleted()
        _, deleted = Post.objects.filter(id__in=final_post_ids).delete()
        print("Deleted:")
        for model, model_deleted in deleted.items():
            print(f"  {model}: {model_deleted}")
        sys.exit(1)
