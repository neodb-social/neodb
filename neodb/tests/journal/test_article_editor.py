"""Article editor validation and publishing, through the real form/view."""

import json
from typing import cast

import pytest
from django.test import Client
from django.urls import reverse
from lxml import html

from common.models import SiteConfig
from journal.models import Article
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")


@pytest.fixture
def author():
    user = User.register(email="writer@example.com", username="writer")
    client = Client()
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return user, client


def test_compose_has_explicit_publish_controls_without_creating_article(author):
    _, client = author
    response = client.get(reverse("journal:article_compose"))
    document = html.fromstring(response.content)
    assert document.xpath('//button[@type="submit"][contains(., "Publish article")]')
    assert document.xpath(
        '//form[@data-submit-once][contains(@class, "article-editor-form")]'
    )
    assert document.xpath('//button[@data-article-preview][@type="button"]')
    assert document.xpath('//details[@id="article-publish-settings"]')
    assert not Article.objects.exists()


def test_invalid_form_preserves_text_and_displays_errors(author):
    _, client = author
    response = client.post(
        reverse("journal:article_compose"),
        {
            "title": "",
            "body": "Keep my writing",
            "summary": "Keep my summary",
            "tags": "books",
            "visibility": "99",
            "language": "en",
        },
    )
    assert response.status_code == 400
    document = html.fromstring(response.content)
    assert document.xpath('//div[@role="alert"]')
    assert document.xpath('//details[@id="article-publish-settings"][@open]')
    assert "Keep my writing" in cast(
        str, document.xpath('string(//textarea[@id="id_body"])')
    )
    assert cast(float, document.xpath('count(//ul[@class="errorlist"])')) >= 2
    assert not Article.objects.exists()


def test_publish_and_edit_keep_visibility_and_existing_post(author):
    user, client = author
    data = {
        "title": "First",
        "body": "Original",
        "summary": "A summary",
        "tags": "books, life",
        "visibility": "2",
        "language": "en",
    }
    response = client.post(reverse("journal:article_compose"), data)
    assert response.status_code == 302
    article = Article.objects.get(owner=user.identity)
    assert article.latest_post is not None
    post_id = article.latest_post.pk
    assert article.visibility == 2
    assert article.normalized_tags == ["books", "life"]
    edit_url = reverse("journal:article_edit", args=[article.uuid])
    assert "Save changes" in client.get(edit_url).content.decode()
    data.update(title="Revised", body="Updated")
    assert client.post(edit_url, data).status_code == 302
    article.refresh_from_db()
    assert article.title == "Revised"
    assert article.latest_post is not None
    assert article.latest_post.pk == post_id
    assert article.visibility == 2
    assert Client().get(article.url).status_code in (403, 404)


def test_article_edit_and_delete_are_owner_only(author):
    user, _ = author
    article = Article.update_local_article(
        owner=user.identity, title="Mine", body="Original", visibility=0
    )
    other = User.register(email="other@example.com", username="otherwriter")
    client = Client()
    client.force_login(other, backend="mastodon.auth.OAuth2Backend")
    edit_url = reverse("journal:article_edit", args=[article.uuid])
    assert client.get(edit_url).status_code == 403
    data = {"title": "Hijacked", "body": "x", "visibility": "0", "language": "en"}
    assert client.post(edit_url, data).status_code == 403
    delete_url = reverse("journal:article_delete", args=[article.uuid])
    assert client.get(delete_url).status_code == 403
    assert client.post(delete_url).status_code == 403
    article.refresh_from_db()
    assert (article.title, article.body) == ("Mine", "Original")


def test_sensitive_reader_keeps_cover_and_contents_inside_reveal(author):
    user, client = author
    article = Article.update_local_article(
        owner=user.identity,
        title="Sensitive",
        body="## Private section\n\nText",
        visibility=0,
        sensitive=True,
        tags=["R&D"],
    )
    document = html.fromstring(client.get(article.url).content)
    content = document.find(".//*[@data-article-content]")
    assert content is not None
    assert "hidden" in content.attrib
    assert content.xpath('.//h2[.="Private section"]')
    assert document.xpath('//button[contains(@class,"article-reveal")]')
    assert document.xpath('//a[contains(@href,"?tag=R%26D")]')
    assert not document.xpath("//aside")
    deletes = document.xpath(f'//a[@href="{article.delete_url}"]')
    assert len(deletes) == 2
    for link in deletes:
        menu = link.xpath('ancestor::span[@class="post-action-menu"]')[0]
        labels = [li.text_content().strip() for li in menu.xpath(".//li")]
        assert labels == ["Pin", "Edit", "Make private", "Delete"]
    header = document.xpath('//span[contains(@class,"article-header-actions")]')[0]
    assert not header.xpath('.//span[@class="follow-action"]')
    assert header.xpath('.//a[@title="Like"]') and header.xpath('.//a[@title="Boost"]')


def test_translation_replaces_the_text_but_not_the_cover(author, monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig.system, "lt_api_url", "https://translate.example")
    user, client = author
    article = Article.update_local_article(
        owner=user.identity, title="Covered", body="## Part\n\nText", visibility=0
    )
    Article.objects.filter(pk=article.pk).update(
        metadata={**article.metadata, "cover_url": "https://example.com/cover.jpg"}
    )
    document = html.fromstring(client.get(article.url).content)
    button = document.find('.//a[@class="article-translate-link"]')
    assert button is not None
    assert button.get("hx-target") == f"#article_{article.uuid}_text"
    text = document.get_element_by_id(f"article_{article.uuid}_text")
    assert text.xpath('.//h2[.="Part"]')
    assert not text.xpath('.//img[@class="article-cover"]')
    assert document.xpath(
        f'//*[@id="article_{article.uuid}_content"]/img[@class="article-cover"]'
    )


def test_tag_picker_only_suggests_authors_tags_and_escapes_script_data(author):
    user, client = author
    other = User.register(email="otherwriter@example.com", username="otherwriter")
    Article.objects.create(
        owner=other.identity, title="Other", body="Text", tags=["not-my-tag"]
    )
    Article.objects.create(
        owner=user.identity,
        title="Private",
        body="Text",
        visibility=2,
        tags=["reading", "reading", "</script><script>alert(1)</script>"],
    )
    response = client.get(reverse("journal:article_compose"))
    document = html.fromstring(response.content)
    payload = cast(
        str, document.xpath('string(//script[@id="article-tag-suggestions"])')
    )
    assert json.loads(payload) == ["reading", "</script><script>alert(1)</script>"]
    assert "</script>" not in payload
    assert "not-my-tag" not in response.content.decode()
    # The original input still supports publishing without JavaScript.
    assert document.xpath('//input[@name="tags"][@type="text"]')


def test_invalid_article_keeps_picker_suggestions_and_selected_tags(author):
    user, client = author
    Article.objects.create(
        owner=user.identity, title="Existing", body="Text", tags=["reading"]
    )
    response = client.post(
        reverse("journal:article_compose"),
        {"title": "", "body": "Keep", "visibility": "0", "tags": "reading, new tag"},
    )
    assert response.status_code == 400
    document = html.fromstring(response.content)
    field = document.find('.//input[@name="tags"]')
    assert field is not None
    assert field.get("value") == "reading, new tag"
    assert json.loads(
        cast(str, document.xpath('string(//script[@id="article-tag-suggestions"])'))
    ) == ["reading"]


def test_remote_author_reader_does_not_link_to_anonymous_forbidden_archive(author):
    user, _ = author
    article = Article.update_local_article(
        owner=user.identity,
        title="Remote reader",
        body="Text",
        visibility=0,
        tags=["reading"],
    )
    identity = user.identity
    identity.local = False
    identity.save(update_fields=["local"])
    response = Client().get(article.url)
    assert response.status_code == 200
    document = html.fromstring(response.content)
    archive = reverse("journal:user_article_list", args=[identity.handle])
    assert not document.xpath(f'//a[starts-with(@href,"{archive}")]')
    assert document.xpath('//ul[@class="article-story-tags"]/li[.="reading"]')


def test_translation_swaps_the_summary_and_keeps_the_sensitive_marker(
    author, monkeypatch
):
    calls = []

    def fake_translate(message, lang, src):
        calls.append(message)
        return f"[{lang}] {message}"

    monkeypatch.setattr("journal.views.article.translate", fake_translate)
    user, client = author
    article = Article.update_local_article(
        owner=user.identity,
        title="Titled",
        body="Body <b>",
        summary="Deck & more",
        sensitive=True,
        visibility=0,
    )
    document = html.fromstring(client.get(article.url).content)
    deck = document.get_element_by_id(f"article_{article.uuid}_summary")
    assert (deck.text or "").startswith("Deck & more (")
    response = client.post(reverse("journal:article_translate", args=[article.uuid]))
    fragment = html.fromstring(f"<div>{response.content.decode()}</div>")
    deck = fragment.get_element_by_id(f"article_{article.uuid}_summary")
    assert deck.get("hx-swap-oob") == "true"
    assert deck.get("class") == "article-deck"
    assert (deck.text or "").startswith("[en] Deck & more (")
    assert (deck.text or "").count("(") == 1
    assert "Deck & more" in calls
    assert not any("sensitive" in c for c in calls)

    plain = Article.update_local_article(
        owner=user.identity, title="Plain", body="Body", visibility=0
    )
    response = client.post(reverse("journal:article_translate", args=[plain.uuid]))
    assert f"article_{plain.uuid}_summary" not in response.content.decode()


def test_reader_header_offers_follow_and_the_follow_swap_stays_compact(author):
    user, client = author
    article = Article.update_local_article(
        owner=user.identity, title="Followable", body="Body", visibility=0
    )
    reader = User.register(email="reader@example.com", username="reader")
    reader_client = Client()
    reader_client.force_login(reader, backend="mastodon.auth.OAuth2Backend")
    document = html.fromstring(reader_client.get(article.url).content)
    header = document.xpath('//span[contains(@class,"article-header-actions")]')[0]
    follow = header.xpath('.//span[@class="follow-action"]//a')[0]
    assert follow.get("hx-post").endswith("?compact=1")
    assert follow.get("hx-target") == "closest .follow-action"
    assert not header.xpath(f'.//a[@href="{article.edit_url}"]')
    assert header.xpath('.//span[@class="post-action-menu"]')
    response = reader_client.post(follow.get("hx-post"))
    fragment = html.fromstring(response.content)
    assert fragment.xpath('//a[@title="Click to cancel follow request"]')
    assert not fragment.xpath('//a[@title="Click to mute"]')
    full = reader_client.post(reverse("users:unfollow", args=[user.identity.handle]))
    assert html.fromstring(full.content).xpath('//a[@title="Click to mute"]')
