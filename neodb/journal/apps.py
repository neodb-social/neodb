from django.apps import AppConfig


class JournalConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "journal"

    def ready(self):
        from . import apis  # noqa
        from .jobs import index_catchup, make_private, wrapped  # noqa: F401
