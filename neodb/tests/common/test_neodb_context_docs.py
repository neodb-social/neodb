import re
from pathlib import Path

import pytest

from common.neodb_context import JOURNAL_TERMS, POST_TERMS

VOCABULARY_PAGE = Path(__file__).resolve().parents[3] / "docs" / "ns.md"


@pytest.mark.skipif(
    not VOCABULARY_PAGE.exists(), reason="docs/ is not mounted in the dev container"
)
def test_every_neodb_term_has_an_anchor_on_the_vocabulary_page():
    anchors = set(re.findall(r'id="([^"]+)"', VOCABULARY_PAGE.read_text()))
    terms = {
        term
        for term, definition in {**JOURNAL_TERMS, **POST_TERMS}.items()
        if (definition if isinstance(definition, str) else definition["@id"])
        == "neodb:" + term
    }
    assert terms - anchors == set()
    assert anchors - terms == set()
