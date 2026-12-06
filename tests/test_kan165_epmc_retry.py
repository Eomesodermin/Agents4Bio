"""One retry per Europe PMC search page (KAN-165): a single slow or dropped answer must not lose a feed run."""

from __future__ import annotations

import json
import urllib.error

import pytest

from a4b import paper_search

GOOD = json.dumps({"hitCount": 0, "resultList": {"result": []}}).encode()


def _serve(monkeypatch, answers: list) -> list:
    calls: list[str] = []

    def fake_get(url: str) -> bytes:
        calls.append(url)
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(paper_search, "_get", fake_get)
    return calls


def test_one_timeout_is_retried_and_the_page_is_returned(monkeypatch) -> None:
    calls = _serve(monkeypatch, [TimeoutError("The read operation timed out"), GOOD])
    assert paper_search._page("q", "*", 10)["hitCount"] == 0
    assert len(calls) == 2 and calls[0] == calls[1]


def test_two_timeouts_fail_after_exactly_two_tries(monkeypatch) -> None:
    calls = _serve(monkeypatch, [TimeoutError("slow"), ConnectionResetError("dropped"), GOOD])
    with pytest.raises(paper_search.SearchError, match="could not be reached: ConnectionResetError"):
        paper_search._page("q", "*", 10)
    assert len(calls) == 2


def test_an_http_error_status_is_not_retried(monkeypatch) -> None:
    calls = _serve(monkeypatch, [urllib.error.HTTPError("u", 503, "Service Unavailable", None, None), GOOD])
    with pytest.raises(paper_search.SearchError, match="could not be reached"):
        paper_search._page("q", "*", 10)
    assert len(calls) == 1


def test_a_bad_body_is_not_retried(monkeypatch) -> None:
    calls = _serve(monkeypatch, [b"<html>", GOOD])
    with pytest.raises(paper_search.SearchError, match="not JSON"):
        paper_search._page("q", "*", 10)
    assert len(calls) == 1
