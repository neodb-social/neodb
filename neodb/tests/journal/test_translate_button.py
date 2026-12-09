"""The translate button shows only for a post in another language than the viewer's."""

import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import Client
from django.urls import reverse
from lxml import html

from catalog.models import Edition
from common.models import SiteConfig
from journal.models import Article, Mark, ShelfType
from journal.templatetags.user_actions import translatable_for
from users.models import User


@pytest.mark.parametrize(
    ("post_language", "viewer_language", "expected"),
    [
        ("en", "en", False),
        ("en-US", "en", False),
        ("en_GB", "en", False),
        ("zh", "zh-hans", False),
        ("zh-CN", "zh-hans", False),
        ("zh-tw", "zh-hans", False),
        ("pt", "pt-br", False),
        ("fr", "en", True),
        ("en", "zh-hant", True),
        ("", "en", True),
        (None, "en", True),
    ],
)
def test_translatable_for(
    post_language: str | None, viewer_language: str, expected: bool
) -> None:
    viewer = User(language=viewer_language)
    assert translatable_for(post_language, viewer) is expected


def test_translatable_for_anonymous() -> None:
    assert translatable_for("fr", AnonymousUser()) is False


@pytest.fixture
def translation_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig.system, "lt_api_url", "https://translate.example")


def _reader(language: str) -> Client:
    reader = User.register(email="reader@example.com", username="reader")
    reader.language = language
    reader.save(update_fields=["language"])
    client = Client()
    client.force_login(reader, backend="mastodon.auth.OAuth2Backend")
    return client


def _translate_links(client: Client, url: str) -> list[str]:
    response = client.get(url)
    assert response.status_code == 200
    return html.fromstring(response.content).xpath(
        '//a[contains(@hx-post, "translate")]/@hx-post'
    )


@pytest.mark.django_db(databases="__all__")
@pytest.mark.usefixtures("translation_enabled")
@pytest.mark.parametrize(("viewer_language", "shown"), [("en", True), ("fr", False)])
def test_article_header(viewer_language: str, shown: bool) -> None:
    author = User.register(email="author@example.com", username="author")
    article = Article.update_local_article(
        owner=author.identity, title="Titre", body="Texte", language="fr"
    )
    assert article.latest_post and article.latest_post.language == "fr"
    client = _reader(viewer_language)
    assert bool(_translate_links(client, article.url)) is shown


@pytest.mark.django_db(databases="__all__")
@pytest.mark.usefixtures("translation_enabled")
@pytest.mark.parametrize(("viewer_language", "shown"), [("en", True), ("fr", False)])
def test_item_comments_and_mark_list(viewer_language: str, shown: bool) -> None:
    author = User.register(email="author@example.com", username="author")
    book = Edition.objects.create(title="Livre")
    Mark(author.identity, book).update(
        ShelfType.COMPLETE, "Très bien", visibility=0, language="fr"
    )
    client = _reader(viewer_language)
    for url in (
        reverse("catalog:comments", args=[book.url_path, book.uuid]),
        reverse("catalog:mark_list", args=[book.url_path, book.uuid]),
    ):
        assert bool(_translate_links(client, url)) is shown, url
