import time

import django_rq
from django.core.management.base import (
    BaseCommand,
    CommandError,
    CommandParser,
    OutputWrapper,
)
from django.core.management.color import Style
from rq import Worker

from common.models.site_config import SiteConfig

__all__ = ["SiteCommand", "CommandError", "QueueWaitMixin"]


class SiteCommand(BaseCommand):
    """Base command that ensures SiteConfig is loaded before execution."""

    def execute(self, *args, **options):
        SiteConfig.ensure_loaded()
        return super().execute(*args, **options)


class QueueWaitMixin:
    """The --wait option of a seed command, which holds until the jobs it
    queued for related resources are done."""

    stdout: OutputWrapper
    style: Style
    # the queues of the jobs that fetch related resources
    wait_queues = ["crawl", "fetch"]

    def add_wait_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--wait",
            action="store_true",
            help="wait for the queued related-resource jobs to finish",
        )
        parser.add_argument(
            "--wait-timeout",
            type=int,
            default=1800,
            help="seconds to wait with --wait before giving up (default: 1800)",
        )

    def _wait(self, timeout: int) -> None:
        """Block until the fan-out queues drain.

        Related-resource jobs enqueue further jobs, so an empty queue is only
        conclusive once nothing is running either, and only if it stays that
        way across two consecutive polls.
        """
        queues = [django_rq.get_queue(q) for q in self.wait_queues]
        idle_workers = [q.name for q in queues if Worker.count(queue=q) == 0]
        if idle_workers:
            self.stdout.write(
                self.style.WARNING(
                    f"No worker is listening on {', '.join(idle_workers)}; "
                    "queued jobs will not run until one starts."
                )
            )
        deadline = time.monotonic() + timeout
        quiet = 0
        while time.monotonic() < deadline:
            pending = sum(
                q.count
                + q.started_job_registry.count
                + q.deferred_job_registry.count
                + q.scheduled_job_registry.count
                for q in queues
            )
            if pending == 0:
                quiet += 1
                if quiet >= 2:
                    self.stdout.write("Queued jobs finished.")
                    return
            else:
                quiet = 0
                self.stdout.write(f"  waiting on {pending} queued jobs")
            time.sleep(5)
        self.stdout.write(
            self.style.WARNING(f"Still busy after {timeout}s; stopped waiting.")
        )
