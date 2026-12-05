from unittest.mock import MagicMock, patch

import httpx
import pytest
from requests.exceptions import ConnectionError

from journal.search import JournalIndex, JournalQueryParser


def _queries(n: int) -> list[JournalQueryParser]:
    return [JournalQueryParser(f"q{i}") for i in range(n)]


def _patched(perform):
    # a private instance: read_collection is a cached_property, and caching
    # the mock client's collection on the shared singleton leaks into
    # every later search
    index = JournalIndex()
    client = MagicMock()
    client.multi_search.perform = perform
    return patch.object(index, "_read_client", client), index


@pytest.mark.django_db(databases="__all__")
class TestSearchMany:
    def test_one_request_keeps_query_order(self):
        perform = MagicMock(
            return_value={
                "results": [{"found": 3, "hits": []}, {"found": 5, "hits": []}]
            }
        )
        patcher, index = _patched(perform)
        with patcher:
            results = index.search_many(_queries(2))
        assert perform.call_count == 1
        assert len(perform.call_args.args[0]["searches"]) == 2
        assert [r.total for r in results] == [3, 5]

    def test_backend_error_fails_every_query(self):
        patcher, index = _patched(MagicMock(side_effect=ConnectionError("down")))
        with patcher:
            results = index.search_many(_queries(3))
        assert len(results) == 3
        assert all(r.error and r.total == 0 for r in results)

    def test_backend_error_without_message_is_still_an_error(self):
        patcher, index = _patched(MagicMock(side_effect=httpx.ReadTimeout("")))
        with patcher:
            results = index.search_many(_queries(2))
        assert [r.error for r in results] == ["ReadTimeout"] * 2

    def test_result_count_mismatch_is_invalid(self):
        perform = MagicMock(return_value={"results": [{"found": 1, "hits": []}]})
        patcher, index = _patched(perform)
        with patcher:
            results = index.search_many(_queries(2))
        assert [r.error for r in results] == ["invalid response"] * 2

    def test_result_error_is_kept(self):
        perform = MagicMock(return_value={"results": [{"error": "bad", "code": 400}]})
        patcher, index = _patched(perform)
        with patcher:
            (result,) = index.search_many(_queries(1))
        assert result.error == "bad"


def test_unknown_scope_is_refused():
    with pytest.raises(ValueError):
        JournalQueryParser("x").filter_by_scope("timeline")
