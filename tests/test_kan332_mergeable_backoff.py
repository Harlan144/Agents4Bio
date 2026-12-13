"""KAN-332: mergeable poll backoff tests for merge_worker."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import merge_worker as mw  # noqa: E402
from test_kan294_merge_worker import (  # noqa: E402
    BASE_0,
    HEAD_1,
    HEAD_2,
    _StatefulMockGitHubAPI,
    _make_pr,
)

pytestmark = pytest.mark.usefixtures("no_network")


class _SequenceGetPrAPI:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        idx = self.calls
        self.calls += 1
        return dict(self._responses[idx])


class _PostMergeInvalidatingMockAPI(_StatefulMockGitHubAPI):
    def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        res = super().merge_pr(pr_number, sha, title, message)
        for other_num, other_pr in self.prs.items():
            if other_num != pr_number and other_pr.get("state") == "open":
                other_pr["mergeable"] = None
                other_pr["mergeable_state"] = "unknown"
        return res


@pytest.mark.parametrize(
    "pr",
    [
        {"number": 1, "mergeable": True, "mergeable_state": "clean"},
        {"number": 1, "mergeable": False, "mergeable_state": "dirty"},
        {"number": 1, "state": "open"},
        {"number": 1, "mergeable": None, "mergeable_state": "blocked"},
    ],
)
def test_immediate_return_when_mergeable_known_or_absent(pr: dict[str, Any]) -> None:
    api = _SequenceGetPrAPI([])
    sleeps: list[float] = []

    resolved = mw._read_mergeable_with_single_poll(api, 1, pr, sleep_fn=sleeps.append)

    assert resolved == pr
    assert sleeps == []
    assert api.calls == 0


def test_retry_1_succeeds_after_2s() -> None:
    api = _SequenceGetPrAPI(
        [
            {"number": 1, "mergeable": None, "mergeable_state": "unknown"},
            {"number": 1, "mergeable": True, "mergeable_state": "clean"},
        ]
    )
    sleeps: list[float] = []

    initial = api.get_pr(1)
    resolved = mw._read_mergeable_with_single_poll(api, 1, initial, sleep_fn=sleeps.append)

    assert sleeps == [2.0]
    assert api.calls == 2
    assert resolved["mergeable"] is True
    assert resolved["mergeable_state"] == "clean"


def test_retry_2_succeeds_after_2s_and_4s() -> None:
    api = _SequenceGetPrAPI(
        [
            {"number": 1, "mergeable": None, "mergeable_state": "unknown"},
            {"number": 1, "mergeable": None, "mergeable_state": "unknown"},
            {"number": 1, "mergeable": True, "mergeable_state": "clean"},
        ]
    )
    sleeps: list[float] = []

    initial = api.get_pr(1)
    resolved = mw._read_mergeable_with_single_poll(api, 1, initial, sleep_fn=sleeps.append)

    assert sleeps == [2.0, 4.0]
    assert api.calls == 3
    assert resolved["mergeable"] is True
    assert resolved["mergeable_state"] == "clean"


def test_exhaustion_returns_mergeable_unknown_after_two_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_poll = mw._read_mergeable_with_single_poll
    sleeps: list[float] = []
    monkeypatch.setattr(
        mw,
        "_read_mergeable_with_single_poll",
        lambda api_arg, pr_number, pr, **kw: orig_poll(
            api_arg, pr_number, pr, sleep_fn=sleeps.append, **kw
        ),
    )
    api = _StatefulMockGitHubAPI(
        main_sha=BASE_0,
        prs={1: _make_pr(1, HEAD_1, mergeable=None, mergeable_state="unknown")},
    )
    queue = [
        {"pr_number": 1, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000001"},
    ]

    summary = mw.run_merge_worker(api, queue=queue, verify_repo=False)

    assert summary["merged_count"] == 0
    assert [s["reason"] for s in summary["skipped"]] == ["mergeable_unknown"]
    assert sleeps == [2.0, 4.0]
    assert api.poll_counts[1] == 3


def test_multi_pr_sequential_drain_recovers_after_post_merge_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_poll = mw._read_mergeable_with_single_poll
    sleeps: list[float] = []
    monkeypatch.setattr(
        mw,
        "_read_mergeable_with_single_poll",
        lambda api_arg, pr_number, pr, **kw: orig_poll(
            api_arg, pr_number, pr, sleep_fn=sleeps.append, **kw
        ),
    )
    api = _PostMergeInvalidatingMockAPI(
        main_sha=BASE_0,
        prs={
            1: _make_pr(1, HEAD_1, mergeable=True, mergeable_state="clean"),
            2: _make_pr(2, HEAD_2, mergeable=True, mergeable_state="clean"),
        },
    )
    api.mergeable_after_poll[2] = (True, "clean")
    queue = [
        {"pr_number": 1, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000001", "queue_order": 1},
        {"pr_number": 2, "head_sha": HEAD_2, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000002", "queue_order": 2},
    ]

    summary = mw.run_merge_worker(api, queue=queue, verify_repo=False)

    assert [m["pr_number"] for m in summary["merged"]] == [1, 2]
    assert summary["skipped"] == []
    assert api.poll_counts[1] == 1
    assert api.poll_counts[2] == 2
    assert sleeps == [2.0]
