import json
from types import SimpleNamespace

import pytest

from catalog.common import ParseError, SiteManager, use_local_response
from catalog.models import Edition, ExternalResource, IdType, SiteName, Work
from catalog.models.utils import detect_isbn_asin
from catalog.sites.goodreads import Goodreads


@pytest.mark.django_db(databases="__all__")
class TestBook:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        hyperion = Edition.objects.create(
            title="Hyperion", localized_title=[{"lang": "en", "text": "Hyperion"}]
        )
        hyperion.pages = 500
        hyperion.isbn = "9780553283686"
        hyperion.save()
        self.hbla = ExternalResource.objects.create(
            item=hyperion,
            id_type=IdType.Goodreads,
            id_value="77566",
            metadata={
                "localized_title": [
                    {"lang": "en", "text": "Hyperion"},
                    {"lang": "zh", "text": "海伯利安"},
                ]
            },
        )

    def test_url(self):
        hyperion = Edition.objects.get(title="Hyperion")
        hyperion2 = Edition.get_by_url(hyperion.url)
        assert hyperion == hyperion2
        hyperion2 = Edition.get_by_url(hyperion.uuid)
        assert hyperion == hyperion2
        hyperion2 = Edition.get_by_url("test/" + hyperion.uuid + "/test")
        assert hyperion == hyperion2

    def test_properties(self):
        hyperion = Edition.objects.get(title="Hyperion")
        assert hyperion.title == "Hyperion"
        assert hyperion.pages == 500
        assert hyperion.primary_lookup_id_type == IdType.ISBN
        assert hyperion.primary_lookup_id_value == "9780553283686"
        andymion = Edition(title="Andymion", pages=42)
        assert andymion.pages == 42

    def test_lookupids(self):
        hyperion = Edition.objects.get(title="Hyperion")
        hyperion.asin = "B004G60EHS"
        assert hyperion.primary_lookup_id_type == IdType.ASIN
        assert hyperion.primary_lookup_id_value == "B004G60EHS"
        assert hyperion.isbn is None
        assert hyperion.isbn10 is None

    def test_isbn(self):
        t, n = detect_isbn_asin("0553283685")
        assert t == IdType.ISBN
        assert n == "9780553283686"
        t, n = detect_isbn_asin("9780553283686")
        assert t == IdType.ISBN
        t, n = detect_isbn_asin(" b0043M6780")
        assert t == IdType.ASIN

        hyperion = Edition.objects.get(title="Hyperion")
        assert hyperion.isbn == "9780553283686"
        assert hyperion.isbn10 == "0553283685"
        hyperion.isbn10 = "0575099437"
        assert hyperion.isbn == "9780575099432"
        assert hyperion.isbn10 == "0575099437"

    def test_merge_external_resources(self):
        hyperion = Edition.objects.get(title="Hyperion")
        hyperion.merge_data_from_external_resource(self.hbla)
        assert hyperion.localized_title == [{"lang": "en", "text": "Hyperion"}]
        assert hyperion.other_title == ["海伯利安"]

    def test_get_localized_fields_pick_first_match(self):
        edition = Edition.objects.create(
            title="Fallback",
            localized_title=[
                {"lang": "en", "text": "First Title"},
                {"lang": "en", "text": "Second Title"},
            ],
            localized_description=[
                {"lang": "en", "text": "First Description"},
                {"lang": "en", "text": "Second Description"},
            ],
        )
        assert edition.get_localized_title() == "First Title"
        assert edition.get_localized_description() == "First Description"


@pytest.mark.django_db(databases="__all__")
class TestWork:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.hyperion_hardcover = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "Hyperion"}]
        )
        self.hyperion_hardcover.pages = 481
        self.hyperion_hardcover.isbn = "9780385249492"
        self.hyperion_hardcover.save()
        self.hyperion_print = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "Hyperion"}]
        )
        self.hyperion_print.pages = 500
        self.hyperion_print.isbn = "9780553283686"
        self.hyperion_print.save()
        self.hyperion_ebook = Edition(title="Hyperion")
        self.hyperion_ebook.asin = "B0043M6780"
        self.hyperion_ebook.save()
        self.andymion_print = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "Andymion"}], pages=42
        )
        self.hyperion = Work(localized_title=[{"lang": "en", "text": "Hyperion"}])
        self.hyperion.save()

    def test_work(self):
        assert not self.hyperion_print.sibling_items.exists()
        self.hyperion.editions.add(self.hyperion_print)
        assert not self.hyperion_print.sibling_items.exists()

    def test_merge(self):
        title1 = [{"lang": "zh", "text": "z"}]
        title2 = [{"lang": "en", "text": "e"}]
        w1 = Work.objects.create(localized_title=title1)
        w2 = Work.objects.create(localized_title=title2)
        w2.merge_to(w1)
        assert len(w1.localized_title) == 2

    def test_link(self):
        self.hyperion_print.link_to_related_book(self.hyperion_ebook)
        assert self.hyperion_print.sibling_items.exists()
        assert self.hyperion_ebook.sibling_items.exists()
        work = self.hyperion_print.get_work()
        assert work is not None
        assert work.display_title == self.hyperion_print.display_title
        self.hyperion_print.set_work(None)
        assert not self.hyperion_print.sibling_items.exists()
        assert not self.hyperion_ebook.sibling_items.exists()
        self.hyperion_print.link_to_related_book(self.hyperion_ebook)
        assert self.hyperion_print.sibling_items.exists()
        assert self.hyperion_ebook.sibling_items.exists()
        self.hyperion_ebook.set_work(None)
        assert not self.hyperion_print.sibling_items.exists()
        assert not self.hyperion_ebook.sibling_items.exists()

    def test_link3(self):
        self.hyperion_print.link_to_related_book(self.hyperion_ebook)
        self.hyperion_ebook.link_to_related_book(self.hyperion_hardcover)
        self.hyperion_print.link_to_related_book(self.hyperion_hardcover)
        assert self.hyperion_print.get_work() is not None
        work = self.hyperion_ebook.get_work()
        assert work is not None
        assert work.editions.all().count() == 3

    def test_set_parent_item(self):
        work = Work.objects.create(
            localized_title=[{"lang": "en", "text": "Test Work"}]
        )

        assert self.hyperion_print.get_work() is None

        self.hyperion_print.set_parent_item(work)
        assert self.hyperion_print.get_work() == work
        assert self.hyperion_print in work.editions.all()

        self.hyperion_print.set_parent_item(None)
        assert self.hyperion_print.get_work() is None
        assert self.hyperion_print not in work.editions.all()


@pytest.mark.django_db(databases="__all__")
class TestGoodreads:
    def test_parse(self):
        t_type = IdType.Goodreads
        t_id = "77566"
        t_url = "https://www.goodreads.com/zh/book/show/77566.Hyperion"
        t_url2 = "https://www.goodreads.com/book/show/77566"
        p1 = SiteManager.get_site_cls_by_id_type(t_type)
        p2 = SiteManager.get_site_by_url(t_url)
        assert p1 is not None
        assert p1.id_to_url(t_id) == t_url2
        assert p2 is not None
        assert p2.url_to_id(t_url) == t_id

    @use_local_response
    def test_scrape_g(self):
        t_url = "https://www.goodreads.com/book/show/77566.Hyperion"
        t_url2 = "https://www.goodreads.com/book/show/77566"
        isbn = "9780553283686"
        site = SiteManager.get_site_by_url(t_url, False)
        assert site is not None
        assert site.ready is False
        assert site.url == t_url2
        site.get_resource()
        assert site.ready is False
        assert site.resource is not None
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource.metadata.get("title") == "Hyperion"
        assert site.resource.get_all_lookup_ids().get(IdType.ISBN) == isbn
        assert site.resource.required_resources[0]["id_value"] == "1383900"
        edition = Edition.objects.get(
            primary_lookup_id_type=IdType.ISBN, primary_lookup_id_value=isbn
        )
        resource = edition.external_resources.all().first()
        assert resource is not None
        assert resource.id_type == IdType.Goodreads
        assert resource.id_value == "77566"
        assert resource.cover != "/media/item/default.svg"
        assert edition.isbn == "9780553283686"
        assert edition.format == "paperback"
        assert edition.display_title == "Hyperion"

        edition.delete()
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert site.ready is False
        assert site.url == t_url2
        site.get_resource()
        assert site.ready is True  # previous resource should still exist with data

    @use_local_response
    def test_scrape2(self):
        site = SiteManager.get_site_by_url(
            "https://www.goodreads.com/book/show/13079982-fahrenheit-451"
        )
        assert site is not None
        site.get_resource_ready()
        assert site.resource is not None
        brief = site.resource.metadata.get("brief")
        assert brief is not None
        assert "<br" not in brief
        assert site.resource.has_cover()
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.has_cover()

    @use_local_response
    def test_asin(self):
        t_url = "https://www.goodreads.com/book/show/45064996-hyperion"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        site.get_resource_ready()
        assert site.resource is not None
        assert isinstance(site.resource.item, Edition)
        print(site.resource.id_type, site.resource.id_value)
        print(site.resource.other_lookup_ids)
        assert site.resource.item.display_title == "Hyperion"
        assert site.resource.item.asin == "B004G60EHS"

    @use_local_response
    def test_work_g(self):
        url = "https://www.goodreads.com/work/editions/153313"
        site = SiteManager.get_site_by_url(url)
        assert site is not None
        p = site.get_resource_ready()
        assert p is not None
        assert p.item is not None
        assert p.item.display_title == "1984"
        url1 = "https://www.goodreads.com/book/show/3597767-rok-1984"
        url2 = "https://www.goodreads.com/book/show/40961427-1984"
        site1 = SiteManager.get_site_by_url(url1)
        assert site1 is not None
        p1 = site1.get_resource_ready()
        assert p1 is not None
        assert p1.item is not None
        site2 = SiteManager.get_site_by_url(url2)
        assert site2 is not None
        p2 = site2.get_resource_ready()
        assert p2 is not None
        assert p2.item is not None
        assert isinstance(p1.item, Edition)
        w1 = p1.item.get_work()
        assert isinstance(p2.item, Edition)
        w2 = p2.item.get_work()
        assert w1 == w2

    @staticmethod
    def _next_page(apollo_state: dict) -> SimpleNamespace:
        # a page that passes GoodreadsDownloader.validate_response
        src = json.dumps({"props": {"pageProps": {"apolloState": apollo_state}}})
        html = f'<html><body><script id="__NEXT_DATA__">{src}</script></body></html>'
        return SimpleNamespace(text=html, status_code=200)

    @staticmethod
    def _apollo_state(**overrides) -> dict:
        book = {
            "__typename": "Book",
            "legacyId": 406218,
            "title": "Getting Started in Consulting",
            "description": "A guidebook for novice consultants",
            "imageUrl": "https://images.gr-assets.com/books/406218.jpg",
            "details": {
                "__typename": "BookDetails",
                "asin": "0471479691",
                "format": "Paperback",
                "numPages": 304,
                "publicationTime": 1071820800000,
                "publisher": "Wiley",
                "isbn": "0471479691",
                "isbn13": "9780471479697",
                "language": {"__typename": "Language", "name": "English"},
            },
        }
        work = {
            "__typename": "Work",
            "legacyId": 395558,
            "details": {
                "__typename": "WorkDetails",
                "originalTitle": "Getting Started in Consulting, Second Edition",
            },
            "editions": {
                "__typename": "BooksConnection",
                "webUrl": "https://www.goodreads.com/work/editions/395558",
            },
        }
        contributor = {
            "__typename": "Contributor",
            "legacyId": 16734,
            "name": "Alan Weiss",
            "webUrl": "https://www.goodreads.com/author/show/16734.Alan_Weiss",
        }
        for target in (book, work, contributor):
            for k, v in overrides.items():
                if k in target:
                    target[k] = v
        return {"Book:1": book, "Work:1": work, "Contributor:1": contributor}

    def _scrape(self, apollo_state: dict):
        site = Goodreads(id_value="406218")
        return site.scrape(response=self._next_page(apollo_state))

    def test_scrape_full_json(self):
        pd = self._scrape(self._apollo_state())
        assert pd.metadata["title"] == "Getting Started in Consulting"
        assert pd.metadata["brief"] == "A guidebook for novice consultants"
        assert pd.metadata["author"] == ["Alan Weiss"]
        assert pd.metadata["language"] == ["English"]
        assert pd.metadata["release_date"] == "2003-12-19"
        assert pd.lookup_ids[IdType.ISBN] == "9780471479697"
        assert pd.metadata["required_resources"] == [
            {
                "model": "Work",
                "id_type": IdType.Goodreads_Work,
                "id_value": "395558",
                "title": "Getting Started in Consulting, Second Edition",
                "url": "https://www.goodreads.com/work/editions/395558",
            }
        ]

    def test_scrape_partial_json_null_details(self):
        # Goodreads returns null for a sub-object whose GraphQL resolver failed
        with pytest.raises(ParseError):
            self._scrape(self._apollo_state(details=None))

    def test_scrape_partial_json_null_editions(self):
        state = self._apollo_state(editions=None)
        state["Work:1"]["details"] = {"__typename": "WorkDetails"}
        state["Book:1"]["details"]["language"] = None
        state["Book:1"]["description"] = None
        state["Book:1"]["imageUrl"] = None
        pd = self._scrape(state)
        assert pd.metadata["brief"] == ""
        assert "language" not in pd.metadata
        assert pd.metadata["cover_image_url"] is None
        assert pd.lookup_ids[IdType.ISBN] == "9780471479697"
        assert pd.metadata["required_resources"] == [
            {
                "model": "Work",
                "id_type": IdType.Goodreads_Work,
                "id_value": "395558",
                "title": "Getting Started in Consulting",
                "url": "https://www.goodreads.com/work/editions/395558",
            }
        ]

    def test_scrape_partial_json_null_page_props(self):
        site = Goodreads(id_value="406218")
        src = json.dumps({"props": {"pageProps": None}, "title": "x"})
        page = f'<script id="__NEXT_DATA__">{src}</script>'
        with pytest.raises(ParseError):
            site.scrape(response=SimpleNamespace(text=page, status_code=200))


@pytest.mark.django_db(databases="__all__")
class TestGoogleBooks:
    def test_parse(self):
        t_type = IdType.GoogleBooks
        t_id = "hV--zQEACAAJ"
        t_url = "https://books.google.com.bn/books?id=hV--zQEACAAJ&hl=ms"
        t_url2 = "https://books.google.com/books?id=hV--zQEACAAJ"
        p1 = SiteManager.get_site_by_url(t_url)
        p2 = SiteManager.get_site_by_url(t_url2)
        assert p1 is not None
        assert p1.url == t_url2
        assert p1.ID_TYPE == t_type
        assert p1.id_value == t_id
        assert p2 is not None
        assert p2.url == t_url2

    @use_local_response
    def test_scrape(self):
        t_url = "https://books.google.com.bn/books?id=hV--zQEACAAJ"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert site.ready is False
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource is not None
        assert site.resource.metadata.get("title") == "1984 Nineteen Eighty-Four"
        assert site.resource.metadata.get("isbn") == "9781847498571"
        assert site.resource.id_type == IdType.GoogleBooks
        assert site.resource.id_value == "hV--zQEACAAJ"
        assert site.resource.item is not None
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.isbn == "9781847498571"
        assert site.resource.item.localized_title == [
            {"lang": "en", "text": "1984 Nineteen Eighty-Four"}
        ]
        assert site.resource.item.display_title == "1984 Nineteen Eighty-Four"

    @use_local_response
    def test_scrape_without_language(self):
        # A volume that omits the `language` tag must not crash: the localized
        # label `lang` falls back to detection instead of an empty list, which
        # would fail LocalizedLabelSchema (lang must be a string).
        t_url = "https://books.google.com/books?id=nolang_test_id"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource is not None
        assert site.resource.item is not None
        assert isinstance(site.resource.item, Edition)
        lt = site.resource.item.localized_title
        assert len(lt) == 1
        assert lt[0]["text"] == "A Book Without Language"
        assert isinstance(lt[0]["lang"], str) and lt[0]["lang"]
        assert site.resource.item.display_title == "A Book Without Language"


@pytest.mark.django_db(databases="__all__")
class TestBooksTW:
    def test_parse(self):
        t_type = IdType.BooksTW
        t_id = "0010947886"
        t_url = "https://www.books.com.tw/products/0010947886?loc=P_br_60nq68yhb_D_2aabdc_B_1"
        t_url2 = "https://www.books.com.tw/products/0010947886"
        p1 = SiteManager.get_site_by_url(t_url)
        p2 = SiteManager.get_site_by_url(t_url2)
        assert p1 is not None
        assert p2 is not None
        assert p1.url == t_url2
        assert p1.ID_TYPE == t_type
        assert p1.id_value == t_id
        assert p2.url == t_url2

    @use_local_response
    def test_scrape(self):
        t_url = "https://www.books.com.tw/products/0010947886"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert site.ready is False
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource is not None
        assert (
            site.resource.metadata.get("title")
            == "阿拉伯人三千年：從民族、部落、語言、文化、宗教到帝國，綜覽阿拉伯世界的崛起、衰落與再興"
        )
        assert (
            site.resource.metadata.get("orig_title")
            == "Arabs: A 3000-Year History of Peoples, Tribes and Empires"
        )
        assert site.resource.metadata.get("isbn") == "9786263152236"
        assert site.resource.metadata.get("author") == ["Tim Mackintosh-Smith"]
        assert site.resource.metadata.get("translator") == ["吳莉君"]
        assert site.resource.metadata.get("language") == ["繁體中文"]
        assert site.resource.metadata.get("publisher") == ["臉譜"]
        assert site.resource.metadata.get("release_date") == "2023-02-02"
        assert site.resource.metadata.get("binding") == "平裝"
        assert site.resource.metadata.get("pages") == 792
        assert site.resource.metadata.get("price") == "TWD 1050"
        assert site.resource.id_type == IdType.BooksTW
        assert site.resource.id_value == "0010947886"
        assert site.resource.item is not None
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.isbn == "9786263152236"
        assert site.resource.item.format == "paperback"
        assert (
            site.resource.item.display_title
            == "阿拉伯人三千年：從民族、部落、語言、文化、宗教到帝國，綜覽阿拉伯世界的崛起、衰落與再興"
        )
        assert site.resource.item.language == ["zh-tw"]


@pytest.mark.django_db(databases="__all__")
class TestReadmoo:
    def test_parse(self):
        t_type = IdType.Readmoo
        t_id = "210484376000101"
        t_url = "https://readmoo.com/book/210484376000101"
        for u in [
            t_url,
            "http://readmoo.com/book/210484376000101",
            "https://www.readmoo.com/book/210484376000101",
            "https://m.readmoo.com/book/210484376000101",
            "https://readmoo.com/book/210484376000101?utm_source=share",
        ]:
            p = SiteManager.get_site_by_url(u)
            assert p is not None
            assert p.ID_TYPE == t_type
            assert p.id_value == t_id
            assert p.url == t_url

    @use_local_response
    def test_scrape(self):
        # a translated title: 原文作者 restates the author and is not collected
        t_url = "https://readmoo.com/book/210484376000101"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert site.ready is False
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource is not None
        assert site.resource.metadata.get("title") == "我是馬拉拉，也是我自己"
        assert site.resource.metadata.get("subtitle") is None
        assert site.resource.metadata.get("orig_title") == "Finding My Way : A Memoir"
        assert site.resource.metadata.get("author") == ["馬拉拉．優薩福扎伊"]
        assert site.resource.metadata.get("translator") == ["張芷盈"]
        assert site.resource.metadata.get("publisher") == ["天下雜誌出版"]
        assert site.resource.metadata.get("release_date") == "2026-07-02"
        assert site.resource.metadata.get("language") == ["zh-tw"]
        assert site.resource.metadata.get("binding") == "流動版面 EPUB"
        # 紙本書定價, not the promotional 電子書售價 of NT$ 323
        assert site.resource.metadata.get("price") == "TWD 430"
        # 字數 is a word count, not a page count
        assert site.resource.metadata.get("pages") is None
        assert site.resource.metadata.get("series") is None
        # the print ISBN identifies the item; the ebook's own is kept for dedupe
        assert site.resource.metadata.get("isbn") == "9786267916254"
        assert site.resource.other_lookup_ids.get(IdType.ISBN) == "9786267916254"
        assert site.resource.metadata.get("eisbn") == "9786267916247"
        brief = site.resource.metadata.get("brief", "")
        assert brief.startswith(
            "大多數人認識的馬拉拉，是那位在十五歲遭塔利班槍擊後倖存"
        )
        # the description is cut before the contributor bios, which describe the
        # people rather than the book and carry the translator's email address
        assert "作者簡介" not in brief
        assert "譯者簡介" not in brief
        assert "@" not in brief
        assert "1 從人權鬥士到牛津大學生" in site.resource.metadata.get("contents", "")
        assert site.resource.id_type == IdType.Readmoo
        assert site.resource.id_value == "210484376000101"
        assert site.resource.item is not None
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.isbn == "9786267916254"
        assert site.resource.item.format == "ebook"
        assert site.resource.item.display_title == "我是馬拉拉，也是我自己"
        assert site.resource.item.language == ["zh-tw"]

    @use_local_response
    def test_scrape_series(self):
        t_url = "https://readmoo.com/book/210453057000101"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        site.get_resource_ready()
        assert site.resource is not None
        assert site.resource.metadata.get("title") == "莊子，從心開始【增訂紀念版】肆"
        assert site.resource.metadata.get("subtitle") == "陶養鬆柔，習慣自然"
        # the volume count Readmoo appends is stripped
        assert site.resource.metadata.get("series") == "莊子，從心開始【增訂紀念版】"
        assert site.resource.metadata.get("author") == ["蔡璧名"]
        assert site.resource.metadata.get("translator") == []
        assert site.resource.metadata.get("isbn") == "9786264442176"
        assert site.resource.metadata.get("eisbn") == "9786264442459"
        assert site.resource.metadata.get("price") == "TWD 500"
        assert site.resource.item is not None
        assert site.resource.item.display_title == "莊子，從心開始【增訂紀念版】肆"
        assert site.resource.item.localized_subtitle == [
            {"lang": "zh-tw", "text": "陶養鬆柔，習慣自然"}
        ]

    @use_local_response
    def test_scrape_eisbn_only(self):
        # no print ISBN listed, so the eISBN identifies the item on its own
        t_url = "https://readmoo.com/book/210395030000101"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        site.get_resource_ready()
        assert site.resource is not None
        assert (
            site.resource.metadata.get("title") == "很小很小的小偏方：女人煩惱一掃而光"
        )
        assert site.resource.metadata.get("isbn") == "9789865636623"
        assert site.resource.other_lookup_ids.get(IdType.ISBN) == "9789865636623"
        # it is the lookup id, so it is not also kept as a backup
        assert site.resource.metadata.get("eisbn") is None
        assert site.resource.metadata.get("price") == "TWD 260"
        assert site.resource.metadata.get("binding") == "固定版面 EPUB"
        # fixed layout titles report 頁數 instead of 字數
        assert site.resource.metadata.get("pages") == 288
        assert site.resource.metadata.get("release_date") is None
        assert site.resource.item is not None
        assert site.resource.item.isbn == "9789865636623"
        assert site.resource.item.format == "ebook"

    @use_local_response
    def test_scrape_ebook_list_price(self):
        # no paper edition, so the list price is labelled 電子書定價
        t_url = "https://readmoo.com/book/210391959000101"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        site.get_resource_ready()
        assert site.resource is not None
        assert site.resource.metadata.get("title") == "中國文化現代化（下）"
        assert site.resource.metadata.get("isbn") == "9789887646259"
        assert site.resource.other_lookup_ids.get(IdType.ISBN) == "9789887646259"
        assert site.resource.metadata.get("eisbn") is None
        # 電子書定價, not the 電子書售價 of NT$ 129
        assert site.resource.metadata.get("price") == "TWD 356"
        assert site.resource.metadata.get("author") == ["歐陽方"]
        assert site.resource.metadata.get("publisher") == ["博學出版社"]
        assert site.resource.metadata.get("release_date") == "2024-07-01"
        assert site.resource.metadata.get("pages") == 40
        assert site.resource.item is not None
        assert site.resource.item.isbn == "9789887646259"
        assert site.resource.item.format == "ebook"

    @use_local_response
    def test_scrape_without_isbn(self):
        # magazines carry neither ISBN nor eISBN
        t_url = "https://readmoo.com/book/220373578000101"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        site.get_resource_ready()
        assert site.resource is not None
        assert (
            site.resource.metadata.get("title") == "康軒學習雜誌進階版469期 2023/01/15"
        )
        assert site.resource.metadata.get("isbn") is None
        assert site.resource.other_lookup_ids.get(IdType.ISBN) is None
        assert site.resource.metadata.get("eisbn") is None
        # 紙本書定價 wins over the 電子書定價 also shown on this page
        assert site.resource.metadata.get("price") == "TWD 360"
        assert site.resource.metadata.get("author") == ["康軒學習雜誌編輯部"]
        assert site.resource.metadata.get("publisher") == ["康軒文教"]
        assert site.resource.metadata.get("release_date") == "2023-01-15"
        assert site.resource.metadata.get("pages") == 64
        assert site.resource.item is not None
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.format == "ebook"


@pytest.mark.django_db(databases="__all__")
class TestDoubanBook:
    def test_parse(self):
        t_type = IdType.DoubanBook
        t_id = "35902899"
        t_url = "https://m.douban.com/book/subject/35902899/"
        t_url2 = "https://book.douban.com/subject/35902899/"
        p1 = SiteManager.get_site_by_url(t_url)
        p2 = SiteManager.get_site_by_url(t_url2)
        assert p1 is not None
        assert p2 is not None
        assert p1.url == t_url2
        assert p1.ID_TYPE == t_type
        assert p1.id_value == t_id
        assert p2.url == t_url2

    @use_local_response
    def test_scrape(self):
        t_url = "https://book.douban.com/subject/35902899/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert site.ready is False
        assert site.get_item() is None
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource is not None
        assert site.resource.site_name == SiteName.Douban
        assert site.resource.metadata.get("title") == "1984 Nineteen Eighty-Four"
        assert site.resource.metadata.get("isbn") == "9781847498571"
        assert site.resource.id_type == IdType.DoubanBook
        assert site.resource.id_value == "35902899"
        assert site.resource.item is not None
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.isbn == "9781847498571"
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.format == "paperback"
        assert site.resource.item.display_title == "1984 Nineteen Eighty-Four"

    @use_local_response
    def test_author_related_resources(self):
        t_url = "https://book.douban.com/subject/36255848/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource is not None
        assert site.resource.metadata.get("title") == "工厂日记"
        related = site.resource.metadata.get("related_resources", [])
        assert len(related) >= 1
        # Author link /author/4608425 should be normalized to full URL
        urls = [r.get("url", "") for r in related]
        assert "https://book.douban.com/author/4608425/" in urls

    @use_local_response
    def test_publisher(self):
        t_url = "https://book.douban.com/subject/35902899/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        res = site.get_resource_ready()
        assert res is not None
        assert res.metadata.get("publisher") == ["Alma Classics"]
        t_url = "https://book.douban.com/subject/1089243/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        res = site.get_resource_ready()
        assert res is not None
        assert res.metadata.get("publisher") == ["花城出版社"]

    @use_local_response
    def test_publication_time_label(self):
        t_url = "https://book.douban.com/subject/25908396/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        res = site.get_resource_ready()
        assert res is not None
        assert res.metadata.get("release_date") == "2014-07-01"
        assert isinstance(res.item, Edition)
        assert res.item.release_date == "2014-07-01"

    @use_local_response
    def test_old_publication_year_label(self):
        t_url = "https://book.douban.com/subject/1089243/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        res = site.get_resource_ready()
        assert res is not None
        assert res.metadata.get("release_date") == "1999-03"

    @use_local_response
    def test_subtitle_heading(self):
        t_url = "https://book.douban.com/subject/25985021/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        res = site.get_resource_ready()
        assert res is not None
        assert res.metadata.get("subtitle") == "从动物到上帝"
        assert res.metadata.get("imprint") == "见识城邦"
        assert isinstance(res.item, Edition)
        assert [s["text"] for s in res.item.localized_subtitle] == ["从动物到上帝"]

    @use_local_response
    def test_old_subtitle_label(self):
        t_url = "https://book.douban.com/subject/1089243/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        res = site.get_resource_ready()
        assert res is not None
        assert res.metadata.get("subtitle") == "时代三部曲"

    @use_local_response
    def test_work(self):
        url1 = "https://book.douban.com/subject/1089243/"
        url2 = "https://book.douban.com/subject/2037260/"
        site1 = SiteManager.get_site_by_url(url1)
        assert site1 is not None
        p1 = site1.get_resource_ready()
        assert p1 is not None
        assert p1.item is not None
        site2 = SiteManager.get_site_by_url(url2)
        assert site2 is not None
        p2 = site2.get_resource_ready()
        assert p2 is not None
        assert isinstance(p1.item, Edition)
        w1 = p1.item.get_work()
        assert isinstance(p2.item, Edition)
        assert p1.item != p2.item
        w2 = p2.item.get_work()
        assert isinstance(w1, Work)
        assert isinstance(w2, Work)
        assert w1.display_title == "黄金时代"
        assert w2.display_title == "黄金时代"
        assert w1 == w2
        editions = sorted(list(w1.editions.all()), key=lambda e: e.display_title)
        assert len(editions) == 2
        assert editions[0].display_title == "Wang in Love and Bondage"
        assert editions[1].display_title == "黄金时代"


@pytest.mark.django_db(databases="__all__")
class TestAO3:
    def test_parse(self):
        t_type = IdType.AO3
        t_id = "2080878"
        t_url = "https://archiveofourown.org/works/2080878"
        t_url2 = "https://archiveofourown.org/works/2080878?test"
        p1 = SiteManager.get_site_by_url(t_url)
        p2 = SiteManager.get_site_by_url(t_url2)
        assert p1 is not None
        assert p2 is not None
        assert p1.url == t_url
        assert p1.ID_TYPE == t_type
        assert p1.id_value == t_id
        assert p2.url == t_url
        assert p2.ID_TYPE == t_type
        assert p2.id_value == t_id

    @use_local_response
    def test_scrape(self):
        t_url = "https://archiveofourown.org/works/2080878"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert site.ready is False
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource is not None
        assert site.resource.site_name == SiteName.AO3
        assert site.resource.id_type == IdType.AO3
        assert site.resource.id_value == "2080878"
        assert site.resource.item is not None
        assert site.resource.item.display_title == "I Am Groot"
        assert isinstance(site.resource.item, Edition)
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.author[0] == "sherlocksmyth"


@pytest.mark.django_db(databases="__all__")
class TestQidian:
    def test_parse(self):
        t_type = IdType.Qidian
        t_id = "1010868264"
        t_url = "https://www.qidian.com/book/1010868264/"
        t_url2 = "https://book.qidian.com/info/1010868264/"
        p1 = SiteManager.get_site_by_url(t_url)
        p2 = SiteManager.get_site_by_url(t_url2)
        assert p1 is not None
        assert p2 is not None
        assert p1.url == t_url2
        assert p1.ID_TYPE == t_type
        assert p1.id_value == t_id
        assert p2.url == t_url2

    @use_local_response
    def test_scrape(self):
        t_url = "https://book.qidian.com/info/1010868264/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert site.ready is False
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource is not None
        assert site.resource.site_name == SiteName.Qidian
        assert site.resource.id_type == IdType.Qidian
        assert site.resource.id_value == "1010868264"
        assert site.resource.item is not None
        assert site.resource.item.display_title == "诡秘之主"
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.author[0] == "爱潜水的乌贼"

    @use_local_response
    def test_scrape_without_description(self):
        # A page whose description paragraph is missing must not produce a
        # localized_description entry with text=None, which would fail
        # EditionSchema validation.
        t_url = "https://book.qidian.com/info/1035420986/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource is not None
        assert site.resource.metadata["localized_description"] == []
        assert site.resource.item is not None
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.localized_description == []


@pytest.mark.django_db(databases="__all__")
class TestStoryGraph:
    def test_parse(self):
        t_type = IdType.StoryGraph
        t_id = "fbdd6b7c-f512-47f2-aa94-d8bf0d5f5175"
        t_url = (
            "https://app.thestorygraph.com/books/fbdd6b7c-f512-47f2-aa94-d8bf0d5f5175"
        )
        p1 = SiteManager.get_site_by_url(t_url)
        assert p1 is not None
        assert p1.url == t_url
        assert p1.ID_TYPE == t_type
        assert p1.id_value == t_id

    @pytest.mark.parametrize(
        ("published", "expected"),
        [
            ("May 2020", "2020-05"),
            ("17th May 2020", "2020-05-17"),
            ("2020", "2020"),
        ],
    )
    def test_edition_date(self, published, expected, monkeypatch):
        from lxml import html

        from catalog.sites.storygraph import StoryGraph, StoryGraphDownloader

        page = html.fromstring(f"""
            <main><div class="book-title-author-and-series"><h3>A book</h3></div>
            <span class="toggle-edition-info-link">first pub 1900</span>
            <div class="edition-info"><p><span>Edition Pub Date:</span> {published}</p></div></main>
        """)
        monkeypatch.setattr(
            StoryGraphDownloader,
            "download",
            lambda self: SimpleNamespace(html=lambda: page),
        )
        result = StoryGraph(id_value="test").scrape()
        assert result.metadata["release_date"] == expected

    @use_local_response
    def test_scrape(self):
        t_url = (
            "https://app.thestorygraph.com/books/fbdd6b7c-f512-47f2-aa94-d8bf0d5f5175"
        )
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert site.ready is False
        site.get_resource_ready()
        assert site.ready is True
        assert site.resource is not None
        assert site.resource.site_name == SiteName.StoryGraph
        assert site.resource.id_type == IdType.StoryGraph
        assert site.resource.id_value == "fbdd6b7c-f512-47f2-aa94-d8bf0d5f5175"
        assert site.resource.item is not None
        assert isinstance(site.resource.item, Edition)
        assert site.resource.item.display_title == "Hagakure: The Book of the Samurai"
        assert "Yamamoto Tsunetomo" in site.resource.item.author
        assert site.resource.item.pages == 179
        # The work was first published in 1716. This paperback has no edition date.
        assert site.resource.item.release_date is None
        assert site.resource.item.translator == ["William Scott Wilson"]
        assert (
            site.resource.metadata.get("cover_image_url")
            == "https://cdn.thestorygraph.com/v5ww79cqwwzokciey1wj61u3wnbg"
        )
