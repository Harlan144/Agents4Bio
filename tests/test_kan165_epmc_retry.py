"""Retries per Europe PMC search page (KAN-165, updated KAN-402): transient failures retry up to three attempts."""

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


def test_three_timeouts_fail_after_three_tries(monkeypatch) -> None:
    calls = _serve(monkeypatch, [TimeoutError("slow"), ConnectionResetError("dropped"), TimeoutError("again"), GOOD])
    with pytest.raises(paper_search.SearchError, match="could not be reached: TimeoutError"):
        paper_search._page("q", "*", 10)
    assert len(calls) == 3


def test_a_transient_http_503_retries_up_to_three_tries(monkeypatch) -> None:
    answers = [urllib.error.HTTPError("u", 503, "Service Unavailable", None, None) for _ in range(3)] + [GOOD]
    calls = _serve(monkeypatch, answers)
    with pytest.raises(paper_search.SearchError, match="could not be reached: HTTPError: HTTP Error 503"):
        paper_search._page("q", "*", 10)
    assert len(calls) == 3


def test_a_non_transient_http_404_is_not_retried(monkeypatch) -> None:
    calls = _serve(monkeypatch, [urllib.error.HTTPError("u", 404, "Not Found", None, None), GOOD])
    with pytest.raises(paper_search.SearchError, match="could not be reached"):
        paper_search._page("q", "*", 10)
    assert len(calls) == 1


def test_a_bad_body_is_not_retried(monkeypatch) -> None:
    calls = _serve(monkeypatch, [b"<html>", GOOD])
    with pytest.raises(paper_search.SearchError, match="not JSON"):
        paper_search._page("q", "*", 10)
    assert len(calls) == 1
