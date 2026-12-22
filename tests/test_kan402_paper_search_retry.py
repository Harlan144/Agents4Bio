"""KAN-402: retry transient Europe PMC HTTP statuses and connection resets in paper_search._page."""

from __future__ import annotations

import http.client
import io
import json
from pathlib import Path
import sys
import urllib.error

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import paper_search  # noqa: E402


def _ok_body(pmcid: str = "PMC0000001") -> bytes:
    return json.dumps({
        "hitCount": 1,
        "nextCursorMark": None,
        "resultList": {"result": [{"pmcid": pmcid, "license": "cc by"}]},
    }).encode("utf-8")


def _http_error(
    code: int,
    msg: str = "error",
    *,
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    msg_headers = http.client.HTTPMessage()
    for key, value in (headers or {}).items():
        msg_headers[key] = value
    fp = io.BytesIO(b"")
    return urllib.error.HTTPError("https://www.ebi.ac.uk/europepmc/webservices/rest/search", code, msg, msg_headers, fp)


def _install_sequence(monkeypatch: pytest.MonkeyPatch, outcomes: list[object]) -> tuple[list[int], list[float]]:
    calls: list[int] = []
    sleeps: list[float] = []

    def fake_get(url: str) -> bytes:
        idx = len(calls)
        calls.append(idx + 1)
        outcome = outcomes[idx]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(paper_search, "_get", fake_get)
    monkeypatch.setattr(paper_search.time, "sleep", sleeps.append)
    return calls, sleeps


@pytest.mark.parametrize("status", sorted(paper_search.PAGE_RETRY_STATUSES))
def test_transient_http_status_retries_and_succeeds(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    err = _http_error(status, f"status {status}")
    calls, sleeps = _install_sequence(monkeypatch, [err, _ok_body()])

    payload = paper_search._page("alpha", "*", 10)

    assert payload["hitCount"] == 1
    assert calls == [1, 2]
    assert sleeps == [paper_search.PAGE_RETRY_BASE_SECONDS]
    assert err.fp.closed


@pytest.mark.parametrize("raw_header, expected_sleep", [
    ("4", 4.0),
    ("0", 0.0),
    ("120", paper_search.PAGE_RETRY_MAX_SECONDS),
    ("not-a-number", paper_search.PAGE_RETRY_BASE_SECONDS),
    ("-5", paper_search.PAGE_RETRY_BASE_SECONDS),
    ("nan", paper_search.PAGE_RETRY_BASE_SECONDS),
    ("inf", paper_search.PAGE_RETRY_BASE_SECONDS),
])
def test_429_honors_bounded_numeric_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    raw_header: str,
    expected_sleep: float,
) -> None:
    err = _http_error(429, "Too Many Requests", headers={"Retry-After": raw_header})
    calls, sleeps = _install_sequence(monkeypatch, [err, _ok_body()])

    payload = paper_search._page("alpha", "*", 10)

    assert payload["hitCount"] == 1
    assert calls == [1, 2]
    assert sleeps == [expected_sleep]
    assert err.fp.closed


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_non_transient_4xx_fails_immediately(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    err = _http_error(status, f"client error {status}")
    calls, sleeps = _install_sequence(monkeypatch, [err, _ok_body()])

    with pytest.raises(paper_search.SearchError, match=rf"HTTPError: HTTP Error {status}: client error {status}") as exc_info:
        paper_search._page("alpha", "*", 10)

    assert exc_info.value.__cause__ is err
    assert isinstance(exc_info.value.__cause__, urllib.error.HTTPError)
    assert exc_info.value.__cause__.code == status
    assert calls == [1]
    assert sleeps == []


def test_consecutive_503_raises_after_three_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    errors = [_http_error(503, f"unavailable {i}") for i in range(1, 4)]
    calls, sleeps = _install_sequence(monkeypatch, errors)

    with pytest.raises(paper_search.SearchError, match=r"HTTPError: HTTP Error 503: unavailable 3") as exc_info:
        paper_search._page("alpha", "*", 10)

    assert exc_info.value.__cause__ is errors[2]
    assert isinstance(exc_info.value.__cause__, urllib.error.HTTPError)
    assert exc_info.value.__cause__.code == 503
    assert exc_info.value.__cause__.reason == "unavailable 3"
    assert calls == [1, 2, 3]
    assert sleeps == [1.0, 2.0]
    assert errors[0].fp.closed
    assert errors[1].fp.closed


@pytest.mark.parametrize("exc", [
    ConnectionResetError("reset by peer"),
    urllib.error.URLError("temporary failure"),
    http.client.RemoteDisconnected("closed without response"),
])
def test_transient_connection_error_retries_and_succeeds(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    calls, sleeps = _install_sequence(monkeypatch, [exc, _ok_body()])

    payload = paper_search._page("alpha", "*", 10)

    assert payload["hitCount"] == 1
    assert calls == [1, 2]
    assert sleeps == [1.0]


def test_consecutive_connection_resets_raise_search_error_after_three_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    errors = [ConnectionResetError("reset 1"), ConnectionResetError("reset 2"), ConnectionResetError("reset 3")]
    calls, sleeps = _install_sequence(monkeypatch, errors)

    with pytest.raises(paper_search.SearchError, match=r"ConnectionResetError: reset 3"):
        paper_search._page("alpha", "*", 10)

    assert calls == [1, 2, 3]
    assert sleeps == [1.0, 2.0]


def test_fetch_epmc_licence_caps_attempts_at_two(monkeypatch: pytest.MonkeyPatch) -> None:
    errors = [_http_error(503, "busy 1"), _http_error(503, "busy 2"), _http_error(503, "busy 3")]
    calls, sleeps = _install_sequence(monkeypatch, errors)

    with pytest.raises(paper_search.SearchError, match=r"HTTPError: HTTP Error 503: busy 2") as exc_info:
        paper_search.fetch_epmc_licence("PMC0000001")

    assert exc_info.value.__cause__ is errors[1]
    assert calls == [1, 2]
    assert sleeps == [1.0]
    assert errors[0].fp.closed
