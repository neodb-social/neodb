import time
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.db import connections
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from lxml import html as lxml_html

from catalog.models import (
    Edition,
    Game,
    IdType,
    Movie,
    Podcast,
    PodcastEpisode,
    TVEpisode,
)
from journal.jobs.migrations import backfill_member_progress_from_notes_20260720
from journal.models import (
    Comment,
    Mark,
    Note,
    Review,
    ShelfMemberProgress,
    ShelfLogEntry,
    ShelfType,
    TagManager,
)
from mastodon.models.mastodon import MastodonAccount
from takahe.utils import Takahe
from users.models import User


@pytest.mark.django_db(databases="__all__")
def test_tag_manager_recent_orders_by_last_used():
    user = User.register(email="recent@example.com", username="recentuser")
    other = User.register(email="other-recent@example.com", username="otherrecent")
    book_a = Edition.objects.create(title="A")
    book_b = Edition.objects.create(title="B")

    TagManager.tag_item_for_owner(user.identity, book_a, ["alpha"])
    time.sleep(0.01)
    TagManager.tag_item_for_owner(user.identity, book_b, ["beta"])
    TagManager.tag_item_for_owner(other.identity, book_a, ["other-only"])

    titles = user.identity.tag_manager.get_recent_titles(limit=10)
    assert titles == ["beta", "alpha"]


@pytest.mark.django_db(databases="__all__")
def test_tag_manager_popular_orders_by_count():
    user = User.register(email="popular@example.com", username="popularuser")
    other = User.register(email="other-pop@example.com", username="otherpop")
    b1 = Edition.objects.create(title="b1")
    b2 = Edition.objects.create(title="b2")
    b3 = Edition.objects.create(title="b3")

    TagManager.tag_item_for_owner(user.identity, b1, ["common", "rare"])
    TagManager.tag_item_for_owner(user.identity, b2, ["common"])
    TagManager.tag_item_for_owner(user.identity, b3, ["common"])
    TagManager.tag_item_for_owner(other.identity, b1, ["other-only"])

    titles = user.identity.tag_manager.get_popular_titles(limit=10)
    assert titles == ["common", "rare"]


@pytest.mark.django_db(databases="__all__")
def test_tag_manager_popular_caches_for_24h():
    user = User.register(email="cache@example.com", username="cacheuser")
    book = Edition.objects.create(title="cached")
    cache.delete(f"tag_pop:{user.identity.pk}")

    TagManager.tag_item_for_owner(user.identity, book, ["seen"])
    first = user.identity.tag_manager.get_cached_popular_titles()
    assert first == ["seen"]

    # New tag added after the cache is populated should NOT show up until TTL.
    book2 = Edition.objects.create(title="cached2")
    TagManager.tag_item_for_owner(user.identity, book2, ["unseen"])
    second = user.identity.tag_manager.get_cached_popular_titles()
    assert second == ["seen"]

    cache.delete(f"tag_pop:{user.identity.pk}")
    third = user.identity.tag_manager.get_cached_popular_titles()
    assert set(third) == {"seen", "unseen"}


@pytest.mark.django_db(databases="__all__")
def test_mark_editor_embeds_recent_and_popular_tags(client):
    user = User.register(email="mark-tags@example.com", username="marktags")
    other = User.register(email="other-mark@example.com", username="othermark")
    book = Edition.objects.create(title="Marked Book")
    other_book = Edition.objects.create(title="Other Marked Book")

    TagManager.tag_item_for_owner(user.identity, book, ["current"])
    TagManager.tag_item_for_owner(user.identity, other_book, ["future"])
    TagManager.tag_item_for_owner(other.identity, book, ["other-only"])
    cache.delete(f"tag_pop:{user.identity.pk}")

    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    response = client.get(reverse("journal:mark", args=[book.uuid]))

    assert response.status_code == 200
    assert response.context["tags"] == ["current"]
    assert "future" in response.context["recent_tags"]
    assert "current" in response.context["recent_tags"]
    assert set(response.context["popular_tags"]) == {"current", "future"}
    assert "other-only" not in response.content.decode()


@pytest.mark.django_db(databases="__all__")
def test_mark_dialog_inline_flag_and_htmx_forms(client):
    user = User.register(email="mark-inline@example.com", username="markinline")
    book = Edition.objects.create(title="Inline Book")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:mark", args=[book.uuid])

    html = client.get(url).content.decode()
    assert f'hx-post="{url}"' in html
    assert 'name="inline"' not in html

    html = client.get(f"{url}?inline=1&shelf_type=wishlist").content.decode()
    assert 'name="inline" value="1"' in html


@pytest.mark.django_db(databases="__all__")
def test_mark_dialog_boost_choice_only_in_boost_mode(client):
    user = User.register(email="mark-boost@example.com", username="markboost")
    book = Edition.objects.create(title="Boost Book")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:mark", args=[book.uuid])
    assert "mark-boost-choice" not in client.get(url).content.decode()

    MastodonAccount.objects.create(
        handle="markboost@mast.social", user=user, domain="mast.social", uid="1"
    )
    user.preference.mastodon_repost_mode = 0
    user.preference.save(update_fields=["mastodon_repost_mode"])
    assert "mark-boost-choice" in client.get(url).content.decode()

    user.preference.mastodon_repost_mode = 1
    user.preference.save(update_fields=["mastodon_repost_mode"])
    assert "mark-boost-choice" not in client.get(url).content.decode()


def _mark_post_data(**extra):
    data = {
        "status": "complete",
        "rating_grade": "8",
        "text": "great",
        "visibility": "0",
        "tags": "",
        "mark_date": "",
    }
    data.update(extra)
    return data


@pytest.mark.django_db(databases="__all__")
def test_mark_save_plain_post_redirects_back(client):
    user = User.register(email="mark-plain@example.com", username="markplain")
    book = Edition.objects.create(title="Plain Book")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    response = client.post(
        reverse("journal:mark", args=[book.uuid]),
        _mark_post_data(),
        HTTP_REFERER="/timeline/",
    )
    assert response.status_code == 302
    assert response["Location"] == "/timeline/"
    assert Mark(user.identity, book).shelf_type == ShelfType.COMPLETE


@pytest.mark.django_db(databases="__all__")
def test_mark_save_from_item_page_refreshes(client):
    user = User.register(email="mark-page@example.com", username="markpage")
    book = Edition.objects.create(title="Page Book")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    response = client.post(
        reverse("journal:mark", args=[book.uuid]),
        _mark_post_data(),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 204
    assert response["HX-Refresh"] == "true"
    assert Mark(user.identity, book).shelf_type == ShelfType.COMPLETE


@pytest.mark.django_db(databases="__all__")
def test_mark_save_inline_closes_dialog_and_swaps_icon(client):
    user = User.register(email="mark-oob@example.com", username="markoob")
    book = Edition.objects.create(title="OOB Book")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:mark", args=[book.uuid])

    response = client.post(url, _mark_post_data(inline="1"), HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    assert response["HX-Trigger"] == "close_dialog"
    assert "HX-Refresh" not in response
    html = response.content.decode()
    assert f"hx-swap-oob=\"outerHTML:[data-mark-item='{book.uuid}']\"" in html
    assert f'data-mark-item="{book.uuid}"' in html
    assert "fa-solid fa-bookmark" in html
    assert f'hx-get="{url}?inline=1"' in html
    # list cards get their mark details refreshed too
    assert f"hx-swap-oob=\"outerHTML:[data-mark-detail='{book.uuid}']\"" in html
    assert "great" in html
    assert Mark(user.identity, book).shelf_type == ShelfType.COMPLETE

    response = client.post(url, {"delete": "1", "inline": "1"}, HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    assert response["HX-Trigger"] == "close_dialog"
    html = response.content.decode()
    assert "fa-regular fa-bookmark" in html
    assert f'hx-get="{url}?shelf_type=wishlist&amp;inline=1"' in html
    assert Mark(user.identity, book).shelf_type is None


@pytest.mark.django_db(databases="__all__")
def test_mark_save_crosspost_failure_shows_error_page_over_htmx(client, monkeypatch):
    user = User.register(email="mark-xpost@example.com", username="markxpost")
    book = Edition.objects.create(title="Crosspost Book")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")

    def fail(*args, **kwargs):
        raise ValueError("422")

    monkeypatch.setattr(Mark, "update", fail)
    response = client.post(
        reverse("journal:mark", args=[book.uuid]),
        _mark_post_data(inline="1"),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert response["HX-Retarget"] == "#mark-form-error"
    assert response["HX-Reswap"] == "innerHTML"
    assert "HX-Trigger" not in response
    html = response.content.decode()
    assert "Data saved but unable to crosspost" in html
    assert "Content too long" in html
    assert f"hx-swap-oob=\"outerHTML:[data-mark-item='{book.uuid}']\"" in html


@pytest.mark.django_db(databases="__all__")
def test_mark_save_invalid_input_shows_error_in_dialog(client):
    user = User.register(email="mark-invalid@example.com", username="markinvalid")
    book = Edition.objects.create(title="Invalid Book")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:mark", args=[book.uuid])

    response = client.post(
        url, _mark_post_data(inline="1", visibility="9"), HTTP_HX_REQUEST="true"
    )
    assert response.status_code == 200
    assert response["HX-Retarget"] == "#mark-form-error"
    html = response.content.decode()
    assert "Invalid input" in html
    assert "hx-swap-oob" not in html
    assert Mark(user.identity, book).shelf_type is None

    response = client.post(url, _mark_post_data(visibility="9"))
    assert response.status_code == 400


@pytest.mark.django_db(databases="__all__")
def test_mark_htmx_post_without_session_redirects_to_login(client):
    book = Edition.objects.create(title="Anonymous Book")
    response = client.post(
        reverse("journal:mark", args=[book.uuid]),
        _mark_post_data(inline="1"),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert response["HX-Redirect"].startswith("/account/login")
    assert "Location" not in response

    response = client.post(
        reverse("journal:mark", args=[book.uuid]), _mark_post_data(inline="1")
    )
    assert response.status_code == 302
    assert response["Location"].startswith("/account/login")


def _cover_oob(item) -> str:
    return f"hx-swap-oob=\"outerHTML:[data-cover-mark='{item.uuid}']\""


def _cover_badge(content: bytes, item) -> lxml_html.HtmlElement:
    badges = [
        el
        for el in lxml_html.fragments_fromstring(content.decode())
        if not isinstance(el, str) and el.get("data-cover-mark") == item.uuid
    ]
    assert len(badges) == 1
    return badges[0]


@pytest.mark.django_db(databases="__all__")
def test_mark_save_inline_swaps_cover_badge(client):
    user = User.register(email="mark-cover@example.com", username="markcover")
    book = Edition.objects.create(title="Cover Book")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:mark", args=[book.uuid])

    response = client.post(url, _mark_post_data(inline="1"), HTTP_HX_REQUEST="true")
    assert _cover_oob(book) in response.content.decode()
    badge = _cover_badge(response.content, book)
    assert badge.get("class") == "dc-mark marked"
    assert badge.get("title") == "Read"
    # the page opens the dialog for every badge, so a badge has no request
    assert badge.get("hx-get") is None
    assert badge.xpath(".//i[@class='fa-solid fa-check']")
    assert badge.xpath(".//*[@data-rating='8.0']")

    response = client.post(url, {"delete": "1", "inline": "1"}, HTTP_HX_REQUEST="true")
    badge = _cover_badge(response.content, book)
    assert badge.get("class") == "dc-mark"
    assert badge.get("title") == "Add mark"
    assert badge.get("hx-get") is None


@pytest.mark.django_db(databases="__all__")
def test_mark_dialog_keeps_stored_shelf_over_asked_status(client):
    user = User.register(email="mark-stale@example.com", username="markstale")
    book = Edition.objects.create(title="Stale Card Book")
    Mark(user.identity, book).update(ShelfType.COMPLETE, rating_grade=8)
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:mark", args=[book.uuid])

    # a card rendered before the item was shelved still asks for wishlist
    page = lxml_html.fromstring(
        client.get(f"{url}?shelf_type=wishlist&inline=1").content.decode()
    )
    assert page.xpath('//input[@name="status"]/@value') == ["complete"]

    other = Edition.objects.create(title="Unshelved Book")
    other_url = reverse("journal:mark", args=[other.uuid])
    page = lxml_html.fromstring(
        client.get(f"{other_url}?shelf_type=progress&inline=1").content.decode()
    )
    assert page.xpath('//input[@name="status"]/@value') == ["progress"]


def _finish_logs(mark):
    return list(mark.logs.filter(shelf_type=ShelfType.COMPLETE))


@pytest.mark.django_db(databases="__all__")
def test_mark_again_later_adds_entry_and_post():
    user = User.register(email="again-later@example.com", username="againlater")
    book = Edition.objects.create(title="Again Later Book")
    first_time = timezone.now() - timedelta(days=30)
    Mark(user.identity, book).update(
        ShelfType.COMPLETE, "first", 6, visibility=0, created_time=first_time
    )
    first_post = Mark(user.identity, book).latest_post_id
    assert first_post

    Mark(user.identity, book).update(
        ShelfType.COMPLETE, "second", 9, visibility=0, again=True
    )

    mark = Mark(user.identity, book)
    assert mark.shelf_type == ShelfType.COMPLETE
    assert mark.created_time is not None
    assert mark.created_time > first_time + timedelta(days=29)
    assert mark.rating_grade == 9
    assert mark.comment_text == "second"
    first, second = _finish_logs(mark)
    assert (first.timestamp, first.rating_grade, first.comment_text) == (
        first_time,
        6,
        "first",
    )
    assert (second.timestamp, second.rating_grade, second.comment_text) == (
        mark.created_time,
        9,
        "second",
    )
    assert mark.finish_count == 2
    # the first finish keeps its post; the new one has its own
    assert mark.latest_post_id != first_post
    assert set(mark.all_post_ids) == {first_post, mark.latest_post_id}


@pytest.mark.django_db(databases="__all__")
def test_mark_again_earlier_goes_to_history_only():
    user = User.register(email="again-early@example.com", username="againearly")
    book = Edition.objects.create(title="Again Earlier Book")
    Mark(user.identity, book).update(ShelfType.COMPLETE, "now", 8, visibility=0)
    before = Mark(user.identity, book)
    earlier = timezone.now() - timedelta(days=400)

    Mark(user.identity, book).update(
        ShelfType.COMPLETE, "edited", 7, visibility=0, created_time=earlier, again=True
    )

    mark = Mark(user.identity, book)
    assert mark.created_time == before.created_time
    assert mark.latest_post_id == before.latest_post_id
    assert list(mark.all_post_ids) == [before.latest_post_id]
    # the other fields are saved as an edit of the current mark
    assert (mark.rating_grade, mark.comment_text) == (7, "edited")
    backfilled, current = _finish_logs(mark)
    assert backfilled.timestamp == earlier
    assert (backfilled.rating_grade, backfilled.comment_text) == (None, None)
    assert (current.rating_grade, current.comment_text) == (7, "edited")
    assert mark.finish_count == 2


@pytest.mark.django_db(databases="__all__")
def test_mark_again_is_ignored_off_the_complete_shelf():
    user = User.register(email="again-wish@example.com", username="againwish")
    book = Edition.objects.create(title="Again Wish Book")
    Mark(user.identity, book).update(ShelfType.WISHLIST, visibility=0)
    post = Mark(user.identity, book).latest_post_id

    Mark(user.identity, book).update(ShelfType.WISHLIST, visibility=0, again=True)
    mark = Mark(user.identity, book)
    assert mark.logs.count() == 1
    assert mark.latest_post_id == post

    # a status change is a new entry by itself
    Mark(user.identity, book).update(ShelfType.COMPLETE, visibility=0, again=True)
    assert Mark(user.identity, book).logs.count() == 2


@pytest.mark.django_db(databases="__all__")
def test_mark_again_compares_with_the_finish_not_a_progress_update():
    user = User.register(email="again-prog@example.com", username="againprog")
    book = Edition.objects.create(title="Again Progress Book")
    now = timezone.now()
    finished = now - timedelta(days=10)
    Mark(user.identity, book).update(
        ShelfType.COMPLETE, visibility=0, created_time=finished
    )
    post = Mark(user.identity, book).latest_post_id
    # a progress update on a finished item moves the time of the mark
    assert Mark(user.identity, book).set_progress(Note.ProgressType.PAGE, "9")
    mark = Mark(user.identity, book)
    assert mark.created_time is not None and mark.created_time > finished
    assert mark.status_time(ShelfType.COMPLETE) == finished
    assert not mark.date_is_of_status

    between = now - timedelta(days=5)
    mark.update(ShelfType.COMPLETE, visibility=0, created_time=between, again=True)

    mark = Mark(user.identity, book)
    assert mark.created_time == between
    assert mark.finish_count == 2
    assert mark.latest_post_id != post
    assert mark.date_is_of_status


@pytest.mark.django_db(databases="__all__")
def test_mark_again_compares_with_the_current_finish_after_a_date_change():
    user = User.register(email="again-moved@example.com", username="againmoved")
    book = Edition.objects.create(title="Again Moved Book")
    now = timezone.now()

    def ago(days):
        return now - timedelta(days=days)

    Mark(user.identity, book).update(
        ShelfType.COMPLETE, visibility=0, created_time=ago(20)
    )
    Mark(user.identity, book).update(
        ShelfType.COMPLETE, visibility=0, created_time=ago(10), again=True
    )
    # the current finish moves to a day before the older one
    Mark(user.identity, book).update(
        ShelfType.COMPLETE, visibility=0, created_time=ago(30)
    )
    mark = Mark(user.identity, book)
    assert mark.created_time == ago(30)
    assert mark.status_time(ShelfType.COMPLETE) == ago(20)
    post = mark.latest_post_id

    # later than the current finish, though earlier than the other one
    mark.update(ShelfType.COMPLETE, visibility=0, created_time=ago(25), again=True)

    mark = Mark(user.identity, book)
    assert mark.created_time == ago(25)
    assert mark.latest_post_id != post
    assert mark.finish_count == 3


@pytest.mark.django_db(databases="__all__")
def test_mark_again_leaves_the_remote_posts_of_the_earlier_finish():
    user = User.register(email="again-xpost@example.com", username="againxpost")
    book = Edition.objects.create(title="Again Crosspost Book")
    mark = Mark(user.identity, book)
    mark.update(ShelfType.COMPLETE, visibility=0)
    member = mark.shelfmember
    assert member is not None
    member.metadata = {
        "mastodon_id": "1",
        "mastodon_url": "https://example.social/1",
        "bluesky_id": "at://x/1",
        "bluesky_cid": "c",
        "threads_id": "t",
        "shared_link": "https://example.social/@a/1",
        "other": "kept",
    }
    member.save(update_fields=["metadata"], post_when_save=False, index_when_save=False)

    # an edit keeps the ids, so that it can update those posts
    Mark(user.identity, book).update(ShelfType.COMPLETE, "edited", visibility=0)
    kept = Mark(user.identity, book).metadata
    assert kept is not None and kept["mastodon_id"] == "1"

    Mark(user.identity, book).update(ShelfType.COMPLETE, visibility=0, again=True)
    assert Mark(user.identity, book).metadata == {"other": "kept"}


@pytest.mark.django_db(databases="__all__")
def test_mark_finish_count_follows_the_history():
    user = User.register(email="count@example.com", username="finishcount")
    book = Edition.objects.create(title="Count Book")
    mark = Mark(user.identity, book)
    mark.update(
        ShelfType.COMPLETE,
        visibility=0,
        created_time=timezone.now() - timedelta(days=3),
    )
    assert mark.finish_count == 1
    mark.update(ShelfType.COMPLETE, visibility=0, again=True)
    assert mark.finish_count == 2
    mark.delete_all_logs()
    assert mark.finish_count == 0


@pytest.mark.django_db(databases="__all__")
def test_mark_status_days_skip_progress_updates():
    user = User.register(email="days@example.com", username="statusdays")
    book = Edition.objects.create(title="Days Book")
    mark = Mark(user.identity, book)
    mark.update(ShelfType.PROGRESS, visibility=0)
    assert mark.set_progress(Note.ProgressType.PAGE, "12") is not None

    mark = Mark(user.identity, book)
    assert mark.logs.count() == 2
    first_log = mark.logs.first()
    assert first_log is not None
    start = first_log.timestamp
    assert mark.status_days(ShelfType.PROGRESS) == {timezone.localdate(start)}
    assert mark.status_days(ShelfType.PROGRESS, exclude_time=start) == set()
    assert mark.finish_count == 0


@pytest.mark.django_db(databases="__all__")
def test_mark_dialog_date_line(client):
    user = User.register(email="when-line@example.com", username="whenline")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")

    def dialog(book):
        url = reverse("journal:mark", args=[book.uuid])
        return lxml_html.fromstring(client.get(url).content.decode())

    def shown(page, cls):
        return [
            e.get("hidden") is None
            for e in page.xpath(
                f'//*[@class][contains(concat(" ", @class, " "), " {cls} ")]'
            )
        ]

    new_book = Edition.objects.create(title="Unmarked Book")
    page = dialog(new_book)
    assert page.xpath('//input[@name="mark_when"]/@value') == [""]
    assert page.xpath('//input[@name="again"]/@value') == [""]
    assert not page.xpath('//input[@name="mark_anotherday"]')
    assert page.xpath('//input[@name="mark_date"]/@hidden')
    assert shown(page, "mark-when-now") == [True]
    assert shown(page, "mark-when-earlier") == [True]
    yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
    assert page.xpath(
        '//button[contains(@class, "mark-when-yesterday")]/@data-date'
    ) == [yesterday]
    assert shown(page, "mark-when-saved") == []
    assert shown(page, "mark-when-fix") == []
    assert shown(page, "mark-when-again") == []
    assert not page.xpath('//details[contains(@class, "mark-more")]')
    (zone,) = page.xpath('//*[@class="mark-when-zone"]/@data-tooltip')
    assert timezone.get_current_timezone_name() in zone

    done_book = Edition.objects.create(title="Finished Book")
    when = timezone.now() - timedelta(days=40)
    Mark(user.identity, done_book).update(
        ShelfType.COMPLETE, visibility=0, created_time=when
    )
    page = dialog(done_book)
    (line,) = page.xpath('//div[@class="mark-when"]')
    assert line.get("data-saved-status") == "complete"
    assert line.get("data-saved-date") == timezone.localdate(when).isoformat()
    assert shown(page, "mark-when-now") == [False]
    assert shown(page, "mark-when-saved") == [True]
    assert shown(page, "mark-when-fix") == [True]
    assert shown(page, "mark-when-again") == [True]
    assert not page.xpath('//span[@class="mark-when-saved"]/small')
    # delete is in the menu of the gear beside save
    assert page.xpath('//details[contains(@class, "mark-more")]//button/@form') == [
        "mark_delete"
    ]
    # change date is an item of that menu, and again a toggle on the line
    assert page.xpath(
        '//details[contains(@class, "mark-more")]//button/@aria-checked'
    ) == ["false"]
    assert page.xpath('//span[@class="mark-when-actions"]/button/@aria-pressed') == [
        "false"
    ]

    Mark(user.identity, done_book).update(ShelfType.COMPLETE, visibility=0, again=True)
    page = dialog(done_book)
    (count,) = page.xpath('//span[@class="mark-when-saved"]/small')
    assert count.text_content().split() == ["\u00b7", "2", "times"]

    reading_book = Edition.objects.create(title="Reading Book")
    reading = Mark(user.identity, reading_book)
    reading.update(ShelfType.PROGRESS, visibility=0)
    page = dialog(reading_book)
    assert shown(page, "mark-when-fix") == [True]
    assert shown(page, "mark-when-again") == []
    reading.set_progress(Note.ProgressType.PAGE, "12")
    page = dialog(reading_book)
    assert shown(page, "mark-when-fix") == []
    # with the progress cleared, the date is still that of the update
    Mark(user.identity, reading_book).set_progress(None, None)
    page = dialog(reading_book)
    assert shown(page, "mark-when-fix") == []


@pytest.mark.django_db(databases="__all__")
def test_mark_save_new_entry_now_or_earlier(client):
    user = User.register(email="when-new@example.com", username="whennew")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    today = timezone.localdate()

    def save(title, **extra):
        book = Edition.objects.create(title=title)
        response = client.post(
            reverse("journal:mark", args=[book.uuid]),
            _mark_post_data(**extra),
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 204
        return Mark(user.identity, book).created_time

    def is_now(t):
        return abs(timezone.now() - t) < timedelta(minutes=1)

    assert is_now(save("Now Book"))
    # a date without the choice of it is not used
    past = (today - timedelta(days=3)).isoformat()
    assert is_now(save("Stray Date Book", mark_date=past))
    # today means now, not the fixed hour of a past day
    assert is_now(save("Today Book", mark_when="date", mark_date=today.isoformat()))
    assert is_now(save("Bad Date Book", mark_when="date", mark_date="2026-02-31"))

    saved = timezone.localtime(save("Past Book", mark_when="date", mark_date=past))
    assert (saved.date(), saved.hour) == (today - timedelta(days=3), 22)
    # the switch of pages rendered before the date line
    saved = save("Old Page Book", mark_anotherday="1", mark_date=past)
    assert timezone.localdate(saved) == today - timedelta(days=3)


@pytest.mark.django_db(databases="__all__")
def test_mark_save_again_and_change_date(client):
    user = User.register(email="when-again@example.com", username="whenagain")
    book = Edition.objects.create(title="Rewatch Book")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:mark", args=[book.uuid])
    today = timezone.localdate()

    def day(n):
        return (today - timedelta(days=n)).isoformat()

    def save(**extra):
        return client.post(url, _mark_post_data(**extra), HTTP_HX_REQUEST="true")

    def finish_days():
        return Mark(user.identity, book).status_days(ShelfType.COMPLETE)

    def refused(response):
        return (
            response.status_code == 200
            and response["HX-Retarget"] == "#mark-form-error"
            and "already in your mark history" in response.content.decode()
        )

    assert save(mark_when="date", mark_date=day(10)).status_code == 204
    first_time = Mark(user.identity, book).created_time

    # a save with the saved date untouched is an edit, not a move
    assert save(mark_when="date", mark_date=day(10), text="edited").status_code == 204
    mark = Mark(user.identity, book)
    assert (mark.created_time, mark.comment_text) == (first_time, "edited")
    assert mark.logs.count() == 1

    assert refused(save(again="1", mark_when="date", mark_date=day(10)))
    assert finish_days() == {today - timedelta(days=10)}

    assert save(again="1").status_code == 204
    assert finish_days() == {today - timedelta(days=10), today}
    assert refused(save(again="1"))
    assert Mark(user.identity, book).logs.count() == 2

    # an earlier finish does not move the mark
    current = Mark(user.identity, book).created_time
    assert save(again="1", mark_when="date", mark_date=day(20)).status_code == 204
    assert Mark(user.identity, book).created_time == current
    assert finish_days() == {today - timedelta(days=n) for n in (20, 10, 0)}

    # the date of the current entry moves, but not onto another finish
    assert refused(save(mark_when="date", mark_date=day(20)))
    assert Mark(user.identity, book).created_time == current
    assert save(mark_when="date", mark_date=day(5)).status_code == 204
    assert finish_days() == {today - timedelta(days=n) for n in (20, 10, 5)}
    assert timezone.localdate(Mark(user.identity, book).created_time) == (
        today - timedelta(days=5)
    )

    # a date that came from a progress update is not moved
    current = Mark(user.identity, book).set_progress(Note.ProgressType.PAGE, "3")
    assert current is not None
    assert save(mark_when="date", mark_date=day(7)).status_code == 204
    assert Mark(user.identity, book).created_time == current.timestamp
    assert finish_days() == {today - timedelta(days=n) for n in (20, 10, 5)}

    # again is for the saved status only; a new status is a plain new entry
    assert save(again="1", status="progress").status_code == 204
    assert Mark(user.identity, book).shelf_type == ShelfType.PROGRESS

    # without htmx the refusal is a page
    assert save(status="complete").status_code == 204
    response = client.post(url, _mark_post_data(again="1"))
    assert response.status_code == 200
    assert "already in your mark history" in response.content.decode()


@pytest.mark.django_db(databases="__all__")
def test_cover_marks_returns_badges_of_viewer_shelved_items_only(client):
    user = User.register(email="cover-marks@example.com", username="covermarks")
    other = User.register(email="cover-other@example.com", username="coverother")
    done = Edition.objects.create(title="Done")
    wished = Movie.objects.create(title="Wished")
    dropped = Game.objects.create(title="Dropped")
    theirs = Edition.objects.create(title="Theirs")
    Mark(user.identity, done).update(ShelfType.COMPLETE, rating_grade=8)
    Mark(user.identity, wished).update(ShelfType.WISHLIST)
    Mark(user.identity, dropped).update(ShelfType.DROPPED)
    Mark(other.identity, theirs).update(ShelfType.COMPLETE, rating_grade=6)
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")

    junk = ["bad!", "", "-x", "!" * 22, "z" * 22, "1" * 100_000]
    items = [done.uuid, wished.uuid, dropped.uuid, theirs.uuid, *junk]
    response = client.post(reverse("journal:cover_marks"), {"items": ",".join(items)})
    assert response.status_code == 200
    html = response.content.decode()
    assert html.count('class="dc-mark marked"') == 3
    assert "hx-swap-oob" not in html
    assert f'data-cover-mark="{done.uuid}"' in html
    assert 'title="Read"' in html
    assert 'data-rating="8' in html
    assert f'data-cover-mark="{wished.uuid}"' in html
    assert 'title="To watch"' in html
    assert "fa-solid fa-bookmark" in html
    assert f'data-cover-mark="{dropped.uuid}"' in html
    assert "fa-solid fa-ban" in html
    assert theirs.uuid not in html
    assert 'data-rating="6' not in html


@pytest.mark.django_db(databases="__all__")
def test_cover_marks_queries_do_not_grow_with_covers(client):
    user = User.register(email="cover-n@example.com", username="covern")
    books = [Edition.objects.create(title=f"N{i}") for i in range(6)]
    for b in books:
        Mark(user.identity, b).update(ShelfType.COMPLETE, rating_grade=7)
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:cover_marks")

    def count(n: int) -> int:
        items = ",".join(b.uuid for b in books[:n])
        with (
            CaptureQueriesContext(connections["default"]) as d,
            CaptureQueriesContext(connections["takahe"]) as t,
        ):
            html = client.post(url, {"items": items}).content.decode()
        assert html.count('class="dc-mark marked"') == n
        return len(d.captured_queries) + len(t.captured_queries)

    count(1)
    assert count(1) == count(6)


@pytest.mark.django_db(databases="__all__")
def test_cover_marks_is_a_member_post(client):
    url = reverse("journal:cover_marks")
    assert client.post(url, {"items": ""}).status_code == 302
    user = User.register(email="cover-get@example.com", username="coverget")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    assert client.get(url).status_code == 405
    response = client.post(url, {"items": ""})
    assert response.status_code == 200
    assert response.content.strip() == b""


@pytest.mark.django_db(databases="__all__")
def test_list_card_mark_details_are_swappable_for_viewer(client):
    user = User.register(email="mark-card@example.com", username="markcard")
    other = User.register(email="mark-card2@example.com", username="markcard2")
    book = Edition.objects.create(title="Card Book")
    Mark(user.identity, book).update(ShelfType.COMPLETE, "mine", 7, ["x"], 0)
    Mark(other.identity, book).update(ShelfType.COMPLETE, "theirs", 6, ["y"], 0)
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")

    own = client.get(
        reverse(
            "journal:user_mark_list",
            kwargs={
                "user_name": user.identity.handle,
                "shelf_type": "complete",
                "item_category": "book",
            },
        )
    ).content.decode()
    assert f'data-mark-detail="{book.uuid}"' in own
    assert "mine" in own

    theirs = client.get(
        reverse(
            "journal:user_mark_list",
            kwargs={
                "user_name": other.identity.handle,
                "shelf_type": "complete",
                "item_category": "book",
            },
        )
    ).content.decode()
    assert "data-mark-detail=" not in theirs
    assert "theirs" in theirs


@pytest.mark.django_db(databases="__all__")
def test_timeline_bookmark_reflects_viewer_mark(client):
    user = User.register(email="mark-feed@example.com", username="markfeed")
    other = User.register(email="mark-feed2@example.com", username="markfeed2")
    marked = Edition.objects.create(title="Marked Feed Book")
    unmarked = Edition.objects.create(title="Unmarked Feed Book")
    Mark(other.identity, marked).update(ShelfType.COMPLETE, "a", 8, visibility=0)
    Mark(other.identity, unmarked).update(ShelfType.COMPLETE, "b", 8, visibility=0)
    Mark(user.identity, marked).update(ShelfType.WISHLIST, visibility=0)
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    marked_url = reverse("journal:mark", args=[marked.uuid])
    unmarked_url = reverse("journal:mark", args=[unmarked.uuid])

    # own timeline shows own post with a solid icon
    html = client.get(reverse("social:data")).content.decode()
    assert f'data-mark-item="{marked.uuid}"' in html
    assert f'hx-get="{marked_url}?inline=1"' in html

    # another user's post renders the viewer's state, not the author's
    shelfmember = Mark(other.identity, unmarked).shelfmember
    assert shelfmember is not None and shelfmember.latest_post is not None
    post_url = reverse(
        "journal:post_view",
        kwargs={
            "handle": other.identity.handle,
            "post_pk": shelfmember.latest_post.pk,
        },
    )
    html = client.get(post_url).content.decode()
    assert f'data-mark-item="{unmarked.uuid}"' in html
    assert f'hx-get="{unmarked_url}?shelf_type=wishlist&amp;inline=1"' in html
    assert "fa-solid fa-bookmark" not in html

    # anonymous viewer gets a hollow icon that is not a refresh target
    client.logout()
    html = client.get(post_url).content.decode()
    assert "data-mark-item=" not in html
    assert "fa-regular fa-bookmark" in html


def test_tag_suggestions_endpoint_is_gone() -> None:
    with pytest.raises(NoReverseMatch):
        reverse("journal:tag_suggestions")


@pytest.mark.django_db(databases="__all__")
def test_set_book_progress_logs_change_without_new_post():
    user = User.register(email="progress@example.com", username="progressuser")
    book = Edition.objects.create(title="Progress Book")
    mark = Mark(user.identity, book)
    mark.update(
        ShelfType.PROGRESS,
        "Reading now",
        7,
        visibility=0,
        metadata={"source": "test"},
    )
    initial_log = mark.logs.get()
    initial_log.metadata["source"] = "test"
    initial_log.save(update_fields=["metadata"])
    initial_post_ids = list(mark.all_post_ids)
    initial_member = mark.shelfmember
    assert initial_member is not None
    initial_member_timestamp = initial_member.created_time

    progress_log = mark.set_progress(Note.ProgressType.PAGE, "42")

    assert progress_log is not None
    assert progress_log.pk != initial_log.pk
    assert progress_log.shelf_type == ShelfType.PROGRESS
    assert progress_log.progress_type == Note.ProgressType.PAGE
    assert progress_log.progress_value == "42"
    assert progress_log.comment_text is None
    assert progress_log.rating_grade is None
    assert progress_log.metadata["source"] == "test"
    assert "comment_text" not in progress_log.metadata
    assert "rating_grade" not in progress_log.metadata
    current_progress = ShelfMemberProgress.objects.get(shelf_member=mark.shelfmember)
    assert current_progress.progress_type == Note.ProgressType.PAGE
    assert current_progress.progress_value == "42"
    updated_member = mark.shelfmember
    assert updated_member is not None
    assert updated_member.created_time == progress_log.timestamp
    assert updated_member.created_time > initial_member_timestamp
    assert list(mark.all_post_ids) == initial_post_ids
    assert mark.progress_display == "Page 42"
    assert mark.progress_short_display == "p42"

    unchanged_log = mark.set_progress(Note.ProgressType.PAGE, "42")
    assert unchanged_log is None
    assert ShelfLogEntry.objects.filter(owner=user.identity, item=book).count() == 2

    cleared_log = mark.set_progress(None, None)
    assert cleared_log is not None
    assert cleared_log.progress_type is None
    assert cleared_log.progress_value is None
    assert cleared_log.comment_text is None
    assert cleared_log.rating_grade is None
    assert mark.progress_display == ""
    assert not ShelfMemberProgress.objects.filter(
        shelf_member=mark.shelfmember
    ).exists()
    assert list(mark.all_post_ids) == initial_post_ids

    mark.set_progress(Note.ProgressType.PAGE, "43")
    assert ShelfMemberProgress.objects.filter(shelf_member=mark.shelfmember).exists()
    mark.update(ShelfType.COMPLETE, visibility=0)
    assert not ShelfMemberProgress.objects.filter(
        shelf_member=mark.shelfmember
    ).exists()

    mark.update(ShelfType.PROGRESS, visibility=0)
    mark.set_progress(Note.ProgressType.PAGE, "44")
    assert ShelfMemberProgress.objects.filter(shelf_member=mark.shelfmember).exists()
    mark.update(ShelfType.DROPPED, visibility=0)
    assert not ShelfMemberProgress.objects.filter(
        shelf_member=mark.shelfmember
    ).exists()


@pytest.mark.django_db(databases="__all__")
def test_set_progress_allows_any_item_type_and_shelf():
    user = User.register(email="progress-any@example.com", username="progressany")
    podcast = Podcast.objects.create(title="Progress Podcast")
    book = Edition.objects.create(title="Completed Progress Book")
    podcast_mark = Mark(user.identity, podcast)
    podcast_mark.update(ShelfType.PROGRESS, visibility=0)
    book_mark = Mark(user.identity, book)
    book_mark.update(ShelfType.COMPLETE, visibility=0)

    podcast_log = podcast_mark.set_progress(Note.ProgressType.EPISODE, "12")
    assert podcast_log is not None
    assert podcast_log.shelf_type == ShelfType.PROGRESS
    assert podcast_mark.progress_value == "12"

    # progress on another shelf is logged under that shelf, not as in-progress
    book_log = book_mark.set_progress(Note.ProgressType.PAGE, "42")
    assert book_log is not None
    assert book_log.shelf_type == ShelfType.COMPLETE
    assert book_mark.progress_value == "42"
    assert Mark(user.identity, book).progress_value == "42"

    # progress types still have to match the item type
    with pytest.raises(ValueError):
        podcast_mark.set_progress(Note.ProgressType.PAGE, "3")

    # progress hangs off a mark, so an unmarked item cannot have any
    unmarked = Mark(user.identity, Edition.objects.create(title="Unmarked Book"))
    with pytest.raises(ValueError):
        unmarked.set_progress(Note.ProgressType.PAGE, "1")


@pytest.mark.django_db(databases="__all__")
def test_progress_shelf_renders_progress_bar(client):
    user = User.register(email="progressbar@example.com", username="progressbar")
    book = Edition.objects.create(title="Bar Book")
    book.pages = 400
    book.save()
    mark = Mark(user.identity, book)
    mark.update(ShelfType.PROGRESS, visibility=0)
    mark.set_progress(Note.ProgressType.PAGE, "100")

    url = reverse(
        "journal:profile_shelf_items", args=[user.username, "book", "progress"]
    )

    # Owner sees the progress bar; page 100 of 400 converts to 25%.
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    response = client.get(url)
    assert response.status_code == 200
    owner_content = response.content.decode()
    assert 'class="dc-progress"' in owner_content
    assert "width:25%" in owner_content

    # Reading progress is private: another viewer never sees the bar.
    other = User.register(email="progressbar-other@example.com", username="pbother")
    client.force_login(other, backend="mastodon.auth.OAuth2Backend")
    response = client.get(url)
    assert response.status_code == 200
    assert 'class="dc-progress"' not in response.content.decode()


@pytest.mark.django_db(databases="__all__")
def test_set_book_progress_retries_log_timestamp_collision(monkeypatch):
    user = User.register(email="progress-collision@example.com", username="progressdup")
    book = Edition.objects.create(title="Progress Collision Book")
    mark = Mark(user.identity, book)
    mark.update(ShelfType.PROGRESS, visibility=0)
    collision_time = timezone.now() + timedelta(days=1)
    ShelfLogEntry.objects.create(
        owner=user.identity,
        item=book,
        shelf_type=ShelfType.PROGRESS,
        timestamp=collision_time,
    )
    monkeypatch.setattr(timezone, "now", lambda: collision_time)

    progress_log = mark.set_progress(Note.ProgressType.PAGE, "42")

    assert progress_log is not None
    assert progress_log.timestamp == collision_time + timedelta(microseconds=1)
    assert ShelfLogEntry.objects.filter(
        owner=user.identity,
        item=book,
        shelf_type=ShelfType.PROGRESS,
        timestamp=progress_log.timestamp,
        progress_type=Note.ProgressType.PAGE,
        progress_value="42",
    ).exists()


@pytest.mark.django_db(databases="__all__")
def test_backfill_member_progress_from_latest_progress_note():
    user = User.register(email="backfill-progress@example.com", username="backfillprog")
    current_book = Edition.objects.create(title="Backfilled Progress Book")
    dropped_book = Edition.objects.create(title="Dropped Progress Book")
    existing_book = Edition.objects.create(title="Existing Progress Book")
    current_mark = Mark(user.identity, current_book)
    dropped_mark = Mark(user.identity, dropped_book)
    existing_mark = Mark(user.identity, existing_book)
    current_mark.update(ShelfType.PROGRESS, visibility=0)
    dropped_mark.update(ShelfType.PROGRESS, visibility=0)
    existing_mark.update(ShelfType.PROGRESS, visibility=0)

    now = timezone.now()
    Note.objects.create(
        owner=user.identity,
        item=current_book,
        content="Older progress",
        progress_type=Note.ProgressType.PAGE,
        progress_value="12",
        visibility=0,
        created_time=now - timedelta(days=3),
    )
    Note.objects.create(
        owner=user.identity,
        item=current_book,
        content="Latest progress",
        progress_type=Note.ProgressType.CHAPTER,
        progress_value="4",
        visibility=0,
        created_time=now - timedelta(days=2),
    )
    Note.objects.create(
        owner=user.identity,
        item=current_book,
        content="Newer note without progress",
        visibility=0,
        created_time=now - timedelta(days=1),
    )
    Note.objects.create(
        owner=user.identity,
        item=dropped_book,
        content="Dropped progress",
        progress_type=Note.ProgressType.PAGE,
        progress_value="30",
        visibility=0,
        created_time=now,
    )
    Note.objects.create(
        owner=user.identity,
        item=existing_book,
        content="Progress predating an explicit update",
        progress_type=Note.ProgressType.PAGE,
        progress_value="8",
        visibility=0,
        created_time=now,
    )
    existing_mark.set_progress(Note.ProgressType.PAGE, "99")
    dropped_mark.update(ShelfType.DROPPED, visibility=0)

    candidates = backfill_member_progress_from_notes_20260720()

    assert candidates == 1
    progress = ShelfMemberProgress.objects.get(shelf_member=current_mark.shelfmember)
    assert progress.progress_type == Note.ProgressType.CHAPTER
    assert progress.progress_value == "4"
    assert not ShelfMemberProgress.objects.filter(
        shelf_member=dropped_mark.shelfmember
    ).exists()
    assert (
        ShelfMemberProgress.objects.get(
            shelf_member=existing_mark.shelfmember
        ).progress_value
        == "99"
    )


@pytest.mark.django_db(databases="__all__")
def test_current_book_progress_is_not_inferred_from_logs():
    user = User.register(
        email="current-progress@example.com", username="currentprogress"
    )
    book = Edition.objects.create(title="Current Progress Book")
    mark = Mark(user.identity, book)
    mark.update(ShelfType.PROGRESS, visibility=0)
    mark.set_progress(Note.ProgressType.CHAPTER, "3")

    ShelfMemberProgress.objects.filter(shelf_member=mark.shelfmember).delete()

    fresh_mark = Mark(user.identity, book)
    assert fresh_mark.progress_type is None
    assert fresh_mark.progress_value is None
    assert fresh_mark.logs.filter(progress_value="3").exists()


@pytest.mark.django_db(databases="__all__")
def test_edition_and_profile_show_and_update_book_progress(client):
    user = User.register(email="progress-web@example.com", username="progressweb")
    book = Edition.objects.create(title="Progress Web Book")
    Mark(user.identity, book).update(ShelfType.PROGRESS, visibility=0)
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    note_url = reverse("journal:note", args=[book.uuid])

    response = client.get(book.url)
    assert response.status_code == 200
    content = response.content.decode()
    assert "fa-regular fa-square-plus" in content
    assert "fa-solid fa-percent" in content
    assert f"{note_url}?mode=progress" in content

    response = client.post(
        note_url,
        {
            "mode": "progress",
            "progress_type": "chapter",
            "progress_value": "7",
        },
    )
    assert response.status_code == 302
    assert Note.objects.filter(owner=user.identity, item=book).count() == 0

    response = client.get(book.url)
    content = response.content.decode()
    assert "ch7" in content
    assert "Chapter 7" in content

    response = client.get(
        f"/users/{user.username}/profile/book/progress/items",
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert "ch7" in content
    assert 'class="dc-card"' in content
    assert 'class="dc-progress-badge"' in content
    assert f"{note_url}?mode=progress" in content

    response = client.get(f"{note_url}?mode=progress")
    assert response.status_code == 200
    content = response.content.decode()
    assert 'name="clear_progress"' in content
    assert "fa-regular fa-trash-can" in content

    response = client.post(
        note_url,
        {"mode": "progress", "clear_progress": "1"},
    )
    assert response.status_code == 302
    assert Mark(user.identity, book).progress_value is None

    response = client.get(
        f"/users/{user.username}/profile/book/progress/items",
    )
    assert "fa-solid fa-percent" in response.content.decode()


@pytest.mark.django_db(databases="__all__")
def test_profile_book_progress_badge_hidden_from_non_owner(client):
    owner = User.register(email="progress-owner@example.com", username="progressowner")
    book = Edition.objects.create(title="Private Progress Book")
    mark = Mark(owner.identity, book)
    mark.update(ShelfType.PROGRESS, visibility=0)
    mark.set_progress(Note.ProgressType.CHAPTER, "7")

    viewer = User.register(
        email="progress-viewer@example.com", username="progressviewer"
    )
    client.force_login(viewer, backend="mastodon.auth.OAuth2Backend")

    response = client.get(
        f"/users/{owner.username}/profile/book/progress/items",
    )
    assert response.status_code == 200
    content = response.content.decode()
    # The public shelf still lists the book, but the private reading
    # progress must not leak to anyone other than the owner.
    assert 'class="dc-card"' in content
    assert book.display_title in content
    assert 'class="dc-progress-badge"' not in content
    assert "ch7" not in content
    assert "Chapter 7" not in content


@pytest.mark.django_db(databases="__all__")
def test_note_and_progress_dialog_modes(client):
    user = User.register(email="note-progress@example.com", username="noteprogress")
    book = Edition.objects.create(title="Note Progress Book")
    mark = Mark(user.identity, book)
    mark.update(ShelfType.PROGRESS, visibility=0)
    mark.set_progress(Note.ProgressType.PAGE, "22")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    note_url = reverse("journal:note", args=[book.uuid])

    response = client.get(note_url)
    assert response.status_code == 200
    assert response.context["mode"] == "note"
    assert response.context["form"]["progress_type"].value() == "page"
    assert response.context["form"]["progress_value"].value() == "22"
    assert response.context["form"]["share_to_mastodon"].value() is False

    response = client.get(f"{note_url}?mode=progress")
    assert response.status_code == 200
    assert response.context["mode"] == "progress"

    response = client.post(
        note_url,
        {
            "mode": "progress",
            "progress_type": "track",
            "progress_value": "30",
        },
    )
    assert response.status_code == 400
    assert "progress_type" in response.context["form"].errors
    assert Mark(user.identity, book).progress_value == "22"

    response = client.post(
        note_url,
        {
            "mode": "note",
            "content": "A bound invalid note",
            "visibility": "invalid",
        },
    )
    assert response.status_code == 400
    assert "visibility" in response.context["form"].errors
    assert response.context["form"]["content"].value() == "A bound invalid note"

    response = client.post(
        note_url,
        {
            "mode": "note",
            "content": "A note at another page",
            "title": "",
            "visibility": "0",
            "progress_type": "page",
            "progress_value": "30",
        },
    )
    assert response.status_code == 302
    note = Note.objects.get(owner=user.identity, item=book)
    assert note.progress_value == "30"
    assert Mark(user.identity, book).progress_value == "22"

    response = client.post(
        note_url,
        {
            "mode": "note",
            "content": "A note that updates progress",
            "title": "",
            "visibility": "0",
            "progress_type": "page",
            "progress_value": "31",
            "update_progress": "on",
        },
    )
    assert response.status_code == 302
    assert Mark(user.identity, book).progress_value == "31"

    response = client.get(reverse("journal:note", args=[book.uuid, note.uuid]))
    assert response.status_code == 200
    assert 'id="note-mode-selector"' not in response.content.decode()


@pytest.mark.django_db(databases="__all__")
def test_note_dialog_offers_progress_for_nonbook_item(client):
    user = User.register(email="note-podcast@example.com", username="notepodcast")
    podcast = Podcast.objects.create(title="Note Progress Podcast")
    Mark(user.identity, podcast).update(ShelfType.PROGRESS, visibility=0)
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    note_url = reverse("journal:note", args=[podcast.uuid])

    response = client.get(f"{note_url}?mode=progress")
    assert response.status_code == 200
    assert response.context["mode"] == "progress"
    assert response.context["can_update_progress"] is True

    response = client.post(
        note_url,
        {
            "mode": "progress",
            "progress_type": "episode",
            "progress_value": "9",
        },
    )
    assert response.status_code == 302
    assert Mark(user.identity, podcast).progress_value == "9"
    assert Note.objects.filter(owner=user.identity, item=podcast).count() == 0


@pytest.mark.django_db(databases="__all__")
def test_note_dialog_rejects_progress_update_for_nonprogress_book(client):
    user = User.register(email="note-wishlist@example.com", username="notewishlist")
    book = Edition.objects.create(title="Wishlist Note Book")
    Mark(user.identity, book).update(ShelfType.WISHLIST, visibility=0)
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    note_url = reverse("journal:note", args=[book.uuid])

    response = client.post(
        note_url,
        {
            "mode": "note",
            "content": "Do not update progress",
            "visibility": "0",
            "progress_type": "page",
            "progress_value": "10",
            "update_progress": "on",
        },
    )

    assert response.status_code == 400
    assert "update_progress" in response.context["form"].errors
    assert not Note.objects.filter(owner=user.identity, item=book).exists()


@pytest.mark.django_db(databases="__all__")
class TestMarkWithPosts:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.book = Edition.objects.create(title="Test Book")
        self.user = User.register(email="test@example.com", username="testuser")

    def test_mark_book_progression_with_posts(self):
        """Test marking a book through different statuses and verify posts are created correctly"""
        mark = Mark(self.user.identity, self.book)

        # Initial state - no posts
        assert len(mark.all_post_ids) == 0
        assert len(mark.current_post_ids) == 0
        assert mark.latest_post_id is None
        assert len(mark.logs) == 0

        # Step 1: Mark as wishlist with comment
        mark.update(ShelfType.WISHLIST, "Want to read this book", visibility=1)

        # Refresh mark to get updated data
        mark = Mark(self.user.identity, self.book)

        # Verify wishlist state
        assert mark.shelf_type == ShelfType.WISHLIST
        assert mark.comment_text == "Want to read this book"
        assert mark.visibility == 1

        # Verify posts and logs
        wishlist_logs = list(mark.logs)
        assert len(wishlist_logs) == 1
        assert wishlist_logs[0].shelf_type == "wishlist"

        wishlist_all_posts = list(mark.all_post_ids)
        wishlist_current_posts = list(mark.current_post_ids)
        wishlist_latest_post_id = mark.latest_post_id

        assert len(wishlist_all_posts) == 1
        assert len(wishlist_current_posts) == 1
        assert wishlist_latest_post_id is not None
        assert Takahe.get_post(wishlist_latest_post_id) is not None
        assert (
            wishlist_all_posts[0]
            == wishlist_current_posts[0]
            == wishlist_latest_post_id
        )

        # Step 2: Mark as reading with different comment
        time.sleep(0.001)
        mark.update(
            ShelfType.PROGRESS, "Started reading, looks interesting", visibility=1
        )

        # Refresh mark to get updated data
        mark = Mark(self.user.identity, self.book)

        # Verify reading state
        assert mark.shelf_type == ShelfType.PROGRESS
        assert mark.comment_text == "Started reading, looks interesting"
        assert mark.visibility == 1

        # Verify posts and logs
        logs = list(mark.logs)
        assert len(logs) == 2
        assert [
            (log.shelf_type, log.comment_text, log.rating_grade) for log in logs
        ] == [
            ("wishlist", "Want to read this book", None),
            ("progress", "Started reading, looks interesting", None),
        ]
        reading_all_posts = list(mark.all_post_ids)
        reading_current_posts = list(mark.current_post_ids)
        reading_latest_post_id = mark.latest_post_id

        assert len(reading_all_posts) == 2
        assert len(reading_current_posts) == 1
        assert reading_latest_post_id is not None
        assert Takahe.get_post(reading_latest_post_id) is not None

        # Verify the new post is different from wishlist post
        assert reading_latest_post_id != wishlist_latest_post_id
        assert reading_latest_post_id in reading_all_posts
        assert wishlist_latest_post_id in reading_all_posts
        assert reading_latest_post_id == reading_current_posts[0]

        # Step 3: Mark as completed with final comment
        time.sleep(0.001)
        mark.update(
            ShelfType.COMPLETE, "Finished reading, excellent book!", 8, visibility=1
        )

        # Refresh mark to get updated data
        mark = Mark(self.user.identity, self.book)

        # Verify completed state
        assert mark.shelf_type == ShelfType.COMPLETE
        assert mark.comment_text == "Finished reading, excellent book!"
        assert mark.visibility == 1

        # Verify final posts and logs
        logs = list(mark.logs)
        assert len(logs) == 3
        assert [
            (log.shelf_type, log.comment_text, log.rating_grade) for log in logs
        ] == [
            ("wishlist", "Want to read this book", None),
            ("progress", "Started reading, looks interesting", None),
            ("complete", "Finished reading, excellent book!", 8),
        ]

        final_all_posts = list(mark.all_post_ids)
        final_current_posts = list(mark.current_post_ids)
        final_latest_post_id = mark.latest_post_id

        # Should have 3 posts total (one for each status change)
        assert len(final_all_posts) == 3
        assert len(final_current_posts) == 1
        assert final_latest_post_id is not None
        final_latest_post = Takahe.get_post(final_latest_post_id)
        assert final_latest_post is not None
        assert final_latest_post.state == "new"

        # Verify the latest post is different from previous posts
        assert final_latest_post_id != reading_latest_post_id
        assert final_latest_post_id != wishlist_latest_post_id
        assert final_latest_post_id == final_current_posts[0]

        # Verify all posts are unique
        assert len(set(final_all_posts)) == 3

        # Verify post order and content
        assert wishlist_latest_post_id in final_all_posts
        assert reading_latest_post_id in final_all_posts
        assert final_latest_post_id in final_all_posts

        # previous posts should still exists (not deleted)
        wishlist_latest_post = Takahe.get_post(wishlist_latest_post_id)
        assert wishlist_latest_post is not None
        assert wishlist_latest_post.state == "new"
        reading_latest_post = Takahe.get_post(reading_latest_post_id)
        assert reading_latest_post is not None
        assert reading_latest_post.state == "new"

        # Step 4: Change mark visibility
        time.sleep(0.001)
        mark.update(
            ShelfType.COMPLETE, "Finished reading, excellent book!", visibility=2
        )
        mark = Mark(self.user.identity, self.book)

        # Verify completed state
        assert mark.shelf_type == ShelfType.COMPLETE
        assert mark.comment_text == "Finished reading, excellent book!"
        assert mark.visibility == 2

        # Verify final posts and logs
        logs = list(mark.logs)
        assert len(logs) == 3
        assert [
            (log.shelf_type, log.comment_text, log.rating_grade) for log in logs
        ] == [
            ("wishlist", "Want to read this book", None),
            ("progress", "Started reading, looks interesting", None),
            ("complete", "Finished reading, excellent book!", 8),
        ]

        final2_all_posts = list(mark.all_post_ids)
        final2_current_posts = list(mark.current_post_ids)
        final2_latest_post_id = mark.latest_post_id

        # Should have 3 posts total (one for each status change)
        assert len(final2_all_posts) == 4
        assert len(final2_current_posts) == 2
        assert final_latest_post_id is not None
        assert final2_latest_post_id is not None
        final2_latest_post = Takahe.get_post(final2_latest_post_id)
        assert final2_latest_post is not None
        assert final2_latest_post.state == "new"

        # Verify the latest post is different from previous posts
        assert final2_latest_post != reading_latest_post_id
        assert final2_latest_post != wishlist_latest_post_id
        assert final2_latest_post != final_latest_post
        assert final2_latest_post_id in final2_current_posts
        assert final_latest_post_id in final2_current_posts

        assert len(set(final2_all_posts)) == 4
        assert wishlist_latest_post_id in final2_all_posts
        assert reading_latest_post_id in final2_all_posts
        assert final_latest_post_id in final2_all_posts
        assert final2_latest_post_id in final2_all_posts

        # verify the previous complete post was deleted
        final_latest_post = Takahe.get_post(final_latest_post_id)
        assert final_latest_post is not None
        assert final_latest_post.state == "deleted"

        # Step 5: back to reading for the 2nd time
        time.sleep(0.001)
        mark.update(ShelfType.PROGRESS, "Started reading again", visibility=2)

        # Refresh mark to get updated data
        mark = Mark(self.user.identity, self.book)

        # Verify reading state
        assert mark.shelf_type == ShelfType.PROGRESS
        assert mark.comment_text == "Started reading again"
        assert mark.rating_grade == 8  # this is current behavior
        assert mark.visibility == 2

        # Verify posts and logs
        logs = list(mark.logs)
        assert len(logs) == 4
        assert [
            (log.shelf_type, log.comment_text, log.rating_grade) for log in logs
        ] == [
            ("wishlist", "Want to read this book", None),
            ("progress", "Started reading, looks interesting", None),
            ("complete", "Finished reading, excellent book!", 8),
            ("progress", "Started reading again", 8),
        ]

        reading_all_posts = list(mark.all_post_ids)
        reading_current_posts = list(mark.current_post_ids)
        reading2_latest_post_id = mark.latest_post_id

        assert len(reading_all_posts) == 5
        assert len(reading_current_posts) == 1
        assert reading2_latest_post_id is not None
        assert reading2_latest_post_id in reading_all_posts
        assert reading2_latest_post_id == reading_current_posts[0]
        assert reading2_latest_post_id != reading_latest_post_id

        reading2_latest_post = Takahe.get_post(reading2_latest_post_id)
        assert reading2_latest_post is not None
        assert reading2_latest_post.state == "new"

        # verify the previous reading post was not deleted
        reading_latest_post = Takahe.get_post(reading_latest_post_id)
        assert reading_latest_post is not None
        assert reading_latest_post.state == "new"


def _connect_mastodon(user, default_repost=True):
    """The crosspost switch only renders for users with a connected account."""
    MastodonAccount.objects.create(
        user=user,
        domain="example.social",
        uid=user.username,
        handle=f"{user.username}@example.social",
    )
    user.preference.mastodon_default_repost = default_repost
    user.preference.save()


@pytest.mark.django_db(databases="__all__")
@pytest.mark.parametrize("default_repost", [True, False])
def test_mark_editor_crosspost_switch_follows_preference(client, default_repost):
    suffix = "on" if default_repost else "off"
    user = User.register(email=f"xp-{suffix}@example.com", username=f"xp{suffix}")
    _connect_mastodon(user, default_repost=default_repost)
    book = Edition.objects.create(title="Crosspost Book")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")

    response = client.get(reverse("journal:mark", args=[book.uuid]))
    assert response.status_code == 200
    # the default follows the user's preference, not the form's initial=False
    assert response.context["form"]["share_to_mastodon"].value() is default_repost


@pytest.mark.django_db(databases="__all__")
def test_mark_editor_textarea_comes_from_form(client):
    user = User.register(email="mark-text@example.com", username="marktext")
    book = Edition.objects.create(title="Mark Text Book")
    mark = Mark(user.identity, book)
    mark.update(ShelfType.PROGRESS, "an existing note", visibility=0)
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")

    response = client.get(reverse("journal:mark", args=[book.uuid]))
    assert response.status_code == 200
    content = response.content.decode()
    field = str(response.context["form"]["text"])

    # widget attributes the hand-written textarea carried must survive
    assert 'rows="5"' in field
    assert "autofocus" in field
    # the placeholder holds a raw >!text!< in source, escaped exactly once
    assert "&gt;!text!&lt;" in field
    assert "&amp;gt;" not in content
    # the existing mark comment still prefills the box
    assert "an existing note" in field


@pytest.mark.django_db(databases="__all__")
def test_comment_editor_renders_form_fields(client):
    user = User.register(email="xp-cmt@example.com", username="xpcmt")
    _connect_mastodon(user, default_repost=True)
    ep = TVEpisode.objects.create(title="Crosspost Episode")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")

    response = client.get(reverse("journal:comment", args=[ep.uuid]))
    assert response.status_code == 200
    field = response.context["form"]["share_to_mastodon"]
    assert field.value() is True
    # a comment that does not exist yet defaults to public
    assert response.context["form"]["visibility"].value() == 0


@pytest.mark.django_db(databases="__all__")
def test_comment_editor_preselects_existing_visibility(client):
    user = User.register(email="xp-cmt2@example.com", username="xpcmt2")
    ep = TVEpisode.objects.create(title="Existing Comment Episode")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:comment", args=[ep.uuid])

    assert client.post(url, {"text": "hello", "visibility": "1"}).status_code == 302
    comment = Comment.objects.get(owner=user.identity, item=ep)
    response = client.get(reverse("journal:comment", args=[ep.uuid, comment.uuid]))
    assert response.context["form"]["visibility"].value() == 1
    assert "hello" in response.content.decode()
    # a new comment starts empty and public, and lists the earlier one
    response = client.get(url)
    assert response.context["form"]["visibility"].value() == 0
    assert response.context["earlier_comments"] == [comment]


@pytest.mark.django_db(databases="__all__")
def test_comment_post_round_trip(client):
    user = User.register(email="cmt-post@example.com", username="cmtpost")
    ep = TVEpisode.objects.create(title="Comment Post Episode")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:comment", args=[ep.uuid])

    assert (
        client.post(url, {"text": "first take", "visibility": "0"}).status_code == 302
    )
    comment = Comment.objects.get(owner=user.identity, item=ep)
    assert comment.text == "first take"
    assert comment.visibility == 0

    # an edit names the comment; the item url alone adds another one
    url = reverse("journal:comment", args=[ep.uuid, comment.uuid])
    assert (
        client.post(url, {"text": "second take", "visibility": "1"}).status_code == 302
    )
    comment.refresh_from_db()
    assert comment.text == "second take"
    assert comment.visibility == 1

    # the browser always submits a checked radio, but a malformed visibility is
    # now rejected instead of silently falling back to public
    assert client.post(url, {"text": "x", "visibility": "nope"}).status_code == 400
    comment.refresh_from_db()
    assert comment.text == "second take"

    # surrounding whitespace is preserved, as it was before the form existed
    assert (
        client.post(url, {"text": "  spaced  ", "visibility": "0"}).status_code == 302
    )
    comment.refresh_from_db()
    assert comment.text == "  spaced  "


@pytest.mark.django_db(databases="__all__")
def test_comment_post_records_podcast_position(client):
    user = User.register(email="cmt-pos@example.com", username="cmtpos")
    podcast = Podcast.objects.create(
        localized_title=[{"lang": "en", "text": "Position Podcast"}],
        primary_lookup_id_type=IdType.RSS,
        primary_lookup_id_value="https://example.com/position.xml",
        host=["Host"],
    )
    ep = PodcastEpisode.objects.create(
        localized_title=[{"lang": "en", "text": "Position Episode"}],
        program=podcast,
        guid="position-guid",
        pub_date=timezone.now(),
    )
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:comment", args=[ep.uuid])

    response = client.post(
        url, {"text": "at the good bit", "visibility": "0", "position": "01:02:03"}
    )
    assert response.status_code == 302
    comment = Comment.objects.get(owner=user.identity, item=ep)
    assert comment.metadata["position"] == 3723

    # a zero position is never written, matching the pre-form behaviour (note it
    # also does not clear an already-stored position, hence the fresh episode)
    fresh = PodcastEpisode.objects.create(
        localized_title=[{"lang": "en", "text": "Zero Position Episode"}],
        program=podcast,
        guid="zero-position-guid",
        pub_date=timezone.now(),
    )
    response = client.post(
        reverse("journal:comment", args=[fresh.uuid]),
        {"text": "from the top", "visibility": "0", "position": "00:00:00"},
    )
    assert response.status_code == 302
    zero_comment = Comment.objects.get(owner=user.identity, item=fresh)
    assert "position" not in (zero_comment.metadata or {})


@pytest.mark.django_db(databases="__all__")
def test_review_edit_does_not_default_to_crossposting(client):
    """Editing an existing review must not re-crosspost unless asked."""
    user = User.register(email="rv-edit@example.com", username="rvedit")
    _connect_mastodon(user, default_repost=True)
    book = Edition.objects.create(title="Reviewed Book")
    review = Review.objects.create(owner=user.identity, item=book, title="t", body="b")
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")

    edit = client.get(reverse("journal:review_edit", args=[book.uuid, review.uuid]))
    assert edit.status_code == 200
    assert edit.context["form"]["share_to_mastodon"].value() is False

    # a brand new review still follows the user's preference
    create = client.get(reverse("journal:review_create", args=[book.uuid]))
    assert create.status_code == 200
    assert create.context["form"]["share_to_mastodon"].value() is True


@pytest.mark.django_db(databases="__all__")
@pytest.mark.parametrize("edit_metadata", [False, True])
def test_edit_of_cached_mark_keeps_latest_crosspost(edit_metadata):
    user = User.register(email="mark-edit@example.com", username="markedit")
    book = Edition.objects.create(title="Mark edit")
    mark = Mark(user.identity, book)
    mark.update(ShelfType.COMPLETE, visibility=0, metadata={"mastodon_id": "old"})
    member = mark.shelfmember
    assert member and member.metadata["mastodon_id"] == "old"
    type(member).objects.filter(pk=member.pk).update(metadata={"mastodon_id": "new"})
    metadata = {**member.metadata, "source": "edit"} if edit_metadata else None
    mark.update(ShelfType.COMPLETE, visibility=1, metadata=metadata)
    member.refresh_from_db()
    assert member.visibility == 1
    assert member.metadata["mastodon_id"] == "new"
    if edit_metadata:
        assert member.metadata["source"] == "edit"
