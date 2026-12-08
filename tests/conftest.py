import pytest

from a4b import paper_text


@pytest.fixture(autouse=True)
def mirror_lists_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests written against the Europe PMC fetch see a mirror that holds no paper, so they reach Europe PMC as before.
    tests/test_pmc_mirror.py puts the real listing back."""
    monkeypatch.setattr(paper_text, "_mirror_versions", lambda pmcid: [])
